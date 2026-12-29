# -*- coding: utf-8 -*-
"""Persona identity must travel with the voice: local replies, cloud LLM and DSH."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import personas
from config import load_config
from dsh_agent import DshAgent
from engine import AssistantEngine
from llm import LLMClient, LLMOutcome
from rules import local_parse


class FakeTools:
    def execute(self, name, args, confirmed=False):
        return {"ok": True, "message": "done"}


class RecordingBrain:
    """Mimics both LLMClient and DshAgent: chat() plus set_persona()."""
    enabled = False
    prefer_dsh = False
    model_label = "fake"

    def __init__(self):
        self.persona = None
        self.calls = []

    def set_persona(self, value):
        self.persona = value
        return value

    def chat(self, text, tools):
        self.calls.append((text, self.persona))
        return LLMOutcome(reply="这是一段回答。", provider="fake")


class PersonaCopyTests(unittest.TestCase):
    def test_each_persona_has_own_identity_and_style(self):
        prompts = {}
        for pid in personas.PERSONA_ORDER:
            p = personas.get_persona(pid)
            self.assertEqual(p.name, personas.PERSONA_LABELS[pid])
            self.assertIn(p.name, p.system_prompt)
            self.assertIn("AI 虚拟搭档", p.system_prompt)
            self.assertIn("不是现实中的真人歌手", p.system_prompt)
            self.assertIn("不叫用户“主人”" if pid == "miku" else "不叫用户“主人”", p.system_prompt)
            self.assertNotIn("红莉栖", p.system_prompt)
            prompts[pid] = p.system_prompt
        self.assertNotEqual(prompts['miku'], prompts['luotianyi'])
        self.assertIn('明快', prompts['miku'])
        self.assertIn('温柔', prompts['luotianyi'])

    def test_every_line_is_present_for_both_and_spoken_in_character(self):
        keys = set(personas.PERSONAS['miku'].lines)
        self.assertEqual(keys, set(personas.PERSONAS['luotianyi'].lines))
        for key in keys:
            for pid in personas.PERSONA_ORDER:
                text = personas.line(pid, key)
                self.assertTrue(text.strip(), f'{pid}.{key} 为空')
                self.assertNotIn('初音未来', personas.line('luotianyi', key))
                self.assertNotIn('洛天依', personas.line('miku', key))
        # Core free-form replies differ: they are not one generic voice.
        for key in ('hello', 'thanks', 'bye', 'help', 'who', 'expire_listening'):
            self.assertNotEqual(personas.line('miku', key), personas.line('luotianyi', key), key)

    def test_local_parser_picks_current_persona_lines(self):
        for pid in personas.PERSONA_ORDER:
            for text, key in (('谢谢', 'thanks'), ('再见', 'bye'), ('你是谁', 'who'), ('取消', 'cancel')):
                parsed = local_parse(text, persona=pid)
                self.assertEqual(parsed.kind, 'chat')
                self.assertEqual(parsed.reply, personas.line(pid, key), (pid, text))
        self.assertIn('初音未来', local_parse('你是谁', persona='miku').reply)
        self.assertIn('洛天依', local_parse('你是谁', persona='luotianyi').reply)

    def test_llm_system_message_follows_switches(self):
        cfg = copy.deepcopy(load_config())
        cfg['active_voice'] = 'miku'
        client = LLMClient(cfg)
        miku_msg = client._system_message()['content']
        self.assertIn('初音未来', miku_msg)
        self.assertIn('AI 虚拟搭档', miku_msg)
        self.assertNotIn('洛天依', miku_msg)
        # Old generic 'same you with either voice' identity must be gone.
        self.assertNotIn("都是同一个你", miku_msg)
        self.assertNotIn('傲娇', miku_msg)
        self.assertEqual(client.set_persona('洛天依'), 'luotianyi')
        tianyi_msg = client._system_message()['content']
        self.assertIn('洛天依', tianyi_msg)
        self.assertNotIn('初音未来', tianyi_msg)
        self.assertEqual(client.set_persona('robot'), 'luotianyi')
        self.assertEqual(client.set_persona('mellow'), 'miku')

    def test_dsh_task_prompt_and_fallbacks_follow_persona(self):
        cfg = copy.deepcopy(load_config())
        cfg['active_voice'] = 'miku'
        agent = DshAgent(cfg)
        task = agent._build_task('打开记事本')
        self.assertIn('初音未来', task)
        self.assertIn('AI 虚拟搭档', task)
        self.assertIn('交给我吧', task)
        self.assertIn('用户这次说：打开记事本', task)
        self.assertIn('询问用户是否确认', task)
        self.assertNotIn('红莉栖', task)
        self.assertEqual(agent.set_persona('luotianyi'), 'luotianyi')
        task2 = agent._build_task('整理一下下载文件夹')
        self.assertIn('洛天依', task2)
        self.assertNotIn('初音未来', task2)
        self.assertIn('用户这次说：整理一下下载文件夹', task2)
        self.assertEqual(agent.set_persona('nobody'), 'luotianyi')

    def test_dsh_disabled_and_busy_replies_use_persona(self):
        cfg = copy.deepcopy(load_config())
        agent = DshAgent(cfg)
        agent.set_persona('luotianyi')
        agent.enabled = False
        r = agent.chat('做点复杂的事情', FakeTools())
        self.assertEqual(r.error, 'disabled')
        self.assertEqual(r.reply, personas.line('luotianyi', 'brain_offline'))
        agent.enabled = True
        # A second call while the first is in flight: chat() must return the
        # persona's "busy" line without spawning a real DSH process.
        with tempfile.TemporaryDirectory() as td:
            agent.state_file = Path(td) / 'session.json'
            self.assertTrue(agent._lock.acquire(blocking=False))
            try:
                r2 = agent.chat('做点复杂的事情', FakeTools())
            finally:
                agent._lock.release()
        self.assertEqual(r2.error, 'busy')
        self.assertEqual(r2.reply, personas.line('luotianyi', 'task_busy'))


class EnginePersonaSyncTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg['active_voice'] = 'miku'
        self.brain = RecordingBrain()
        self.engine = AssistantEngine(self.cfg, FakeTools(), llm=self.brain)

    def test_initial_sync_and_set_persona_reach_brain(self):
        self.assertEqual(self.brain.persona, 'miku')
        self.assertEqual(self.engine.set_persona('luotianyi'), 'luotianyi')
        self.assertEqual(self.brain.persona, 'luotianyi')
        self.assertEqual(self.engine.set_persona('bogus'), 'luotianyi')
        self.assertEqual(self.brain.persona, 'luotianyi')

    def test_wake_word_before_cloud_answer_switches_brain_identity(self):
        r = self.engine.handle_utterance('洛天依')
        self.assertEqual(r.kind, 'wake_only')
        self.assertEqual(self.brain.persona, 'luotianyi')
        r2 = self.engine.handle_utterance('给我讲个关于星星的冷笑话吧')
        self.assertTrue(r2.used_llm, r2)
        self.assertEqual(self.brain.calls[-1][1], 'luotianyi')
        self.assertEqual(r2.persona, 'luotianyi')

    def test_expiry_and_confirm_prompts_are_persona_specific(self):
        self.engine.set_persona('miku')
        self.engine.expect_command()
        miku_expire = self.engine.expire_listening()
        self.engine.set_persona('luotianyi')
        self.engine.expect_command()
        tianyi_expire = self.engine.expire_listening()
        self.assertEqual(miku_expire, personas.line('miku', 'expire_listening'))
        self.assertEqual(tianyi_expire, personas.line('luotianyi', 'expire_listening'))
        self.assertNotEqual(miku_expire, tianyi_expire)


if __name__ == '__main__':
    unittest.main(verbosity=2)
