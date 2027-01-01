# -*- coding: utf-8 -*-
"""Deterministic fast paths: common voice commands work locally without the LLM."""
from __future__ import annotations

import re
import urllib.parse
from dataclasses import dataclass, field

from config import clean_text, norm_for_match, strip_punct
from personas import get_persona
from tools import FOLDER_ALIASES, KEY_NAMES, SITE_SEARCH, SITES


@dataclass
class Action:
    name: str
    args: dict = field(default_factory=dict)


@dataclass
class Parsed:
    kind: str  # actions | chat | none
    actions: list[Action] = field(default_factory=list)
    reply: str = ""


# Fallback only: the real wording comes from each persona's own lines.
HELP_TEXT = "我能帮你打开应用、搜索网页、打字、截图、调节音量；复杂的事情会交给 DeepSeek 大脑分步处理。"
SITES_BY_LEN = sorted(SITES.keys(), key=len, reverse=True)
SITE_SEARCH_KEYS = sorted(SITE_SEARCH.keys(), key=len, reverse=True)


def _strip_polite(s: str) -> str:
    s = strip_punct(s)
    s = re.sub(r"^(?:请|麻烦|帮我|请你|能不能|可以)\s*", "", s)
    s = re.sub(r"(?:一下|一下吧|吧|好吗|谢谢|可以吗|好不好)$", "", s).strip()
    return strip_punct(s)


def local_parse(text: str, persona: str | None = None) -> Parsed:
    """Parse one command, or a short chain like '打开记事本，然后输入你好，再保存'."""
    s = clean_text(text)
    # Split only on explicit sequencing words or punctuation; if every clause is
    # understood locally, run them in order. Otherwise parse the original text.
    parts = [p for p in re.split(r"(?:[，,；;]\s*(?:然后|接着|再)?|(?:然后(?:再)?|接着|并且|并|再)\s*)", s) if p.strip()]
    if len(parts) >= 2:
        parsed_parts = [_local_parse_single(p, persona=persona) for p in parts]
        if all(p.kind == "actions" for p in parsed_parts):
            actions: list[Action] = []
            for p in parsed_parts:
                actions.extend(p.actions)
            return Parsed("actions", actions)
    return _local_parse_single(text, persona=persona)


def _local_parse_single(text: str, persona: str | None = None) -> Parsed:
    raw = clean_text(text)
    s = strip_punct(raw)
    if not s:
        return Parsed("none")
    compact = re.sub(r"\s+", "", s)
    low = compact.lower()
    personality = get_persona(persona)

    # ---- canned conversation ----
    if re.fullmatch(r"(?:你好|您好|嗨|哈喽|hello|hi|hey|在吗|在不在|早上好|上午好|下午好|晚上好|早安|晚安)+", low):
        return Parsed("chat", reply=personality.line("greeting", f"你好，我是{personality.short}。有什么需要我帮忙的吗？"))
    if re.search(r"(?:你是谁|介绍一下你|介绍下你|你叫什么)", compact):
        return Parsed("chat", reply=personality.line("who", HELP_TEXT))
    if re.search(r"(?:你能做什么|你会什么|你会做什么|有什么功能|能帮我做什么|怎么用你)", compact):
        return Parsed("chat", reply=personality.line("help", HELP_TEXT))
    if re.fullmatch(r"(?:谢谢你|谢谢|多谢|太感谢了|感谢|辛苦了|谢啦|thankyou|thanks)+", low):
        return Parsed("chat", reply=personality.line("thanks", "不客气，有需要再叫我。"))
    if re.fullmatch(r"(?:再见|拜拜|回头见|先这样|晚安|结束对话|byebye|bye)+", low):
        return Parsed("chat", reply=personality.line("bye", "好的，有需要再叫我。"))
    if re.fullmatch(r"(?:取消|算了|不用了|没事了|没什么|不用|取消吧|当我没说)+", low):
        return Parsed("chat", reply=personality.line("cancel", "好的，取消了。"))
    if re.fullmatch(r"(?:退出助手|关闭助手|退出程序|关掉助手|关闭程序)", compact):
        return Parsed("chat", reply=personality.line("quit_hint", "如果要让我休息，请右键点击托盘里的 NEXA Agent 图标，选择退出。"))

    # ---- site-specific web search ----
    for site in SITE_SEARCH_KEYS:
        # Allow site name case-insensitively (B站 / GitHub) and optional 在…上/去…搜.
        pat = re.compile(r"^(?:请|帮我|麻烦)?(?:打开|去|在)?\s*" + re.escape(site).replace(r"\ ", r"\s*") + r"\s*(?:上|里)?\s*(?:搜索|搜一下|搜一搜|搜|找一下|找|查一下|查|看看)\s*(.+)$", re.IGNORECASE)
        m = pat.match(s)
        if m:
            query = strip_punct(m.group(1)).strip(" \"'“”")
            if query:
                url = SITE_SEARCH[site].format(urllib.parse.quote_plus(query))
                return Parsed("actions", [Action("open_url", {"url": url})])
    # Common speech forms without a verb: "百度一下xxx", "B站搜xxx"
    m = re.match(r"^(百度一下|百度搜索|百度搜|bing一下|必应一下|谷歌一下|谷歌搜索|知乎搜一下|知乎搜索)\s*(.+)$", s, re.IGNORECASE)
    if m:
        tail = m.group(2).strip()
        prefix = m.group(1)
        if tail:
            if prefix.startswith("百度"):
                return Parsed("actions", [Action("search_web", {"query": tail})])
            site = "bing" if prefix.startswith(("bing", "必应")) else "github" if False else "zhihu"
            if prefix.startswith("谷歌"):
                return Parsed("actions", [Action("open_url", {"url": "https://www.google.com/search?q=" + urllib.parse.quote_plus(tail)})])
            if site == "bing":
                return Parsed("actions", [Action("open_url", {"url": "https://cn.bing.com/search?q=" + urllib.parse.quote_plus(tail)})])
            return Parsed("actions", [Action("open_url", {"url": SITE_SEARCH["知乎"].format(urllib.parse.quote_plus(tail))})])

    # ---- generic web search ----
    m = re.match(r"^(?:请|帮我|麻烦)?(?:在网上|上网|网上)?\s*(?:搜索一下|搜索|搜一下|搜一搜|查一下|查一查|查查|帮我查|找一下)\s*(.+)$", s)
    if m and not re.match(r"^(?:当前|现在|窗口|记事本|文档)", m.group(1)):
        query = strip_punct(re.sub(r"^一下\s*", "", m.group(1)))
        if query and query not in ("天气", "时间", "现在几点"):
            return Parsed("actions", [Action("search_web", {"query": query})])
    m = re.match(r"^(?:请|帮我|麻烦)?(?:查一下|查查|查)\s*(.+(?:天气|新闻|价格|股票|汇率|快递|攻略|怎么读|是什么|是谁|怎么样).*)$", s)
    if m:
        return Parsed("actions", [Action("search_web", {"query": strip_punct(m.group(1))})])

    # ---- note taking (before typing rules) ----
    m = re.match(r"^(?:请|帮我|麻烦)?(?:记一下|记一笔|记个笔记|记笔记|帮我记住|记住|备忘一下|记录一下)\s*[:：,，]?\s*(.+)$", s)
    if m:
        note = strip_punct(m.group(1))
        if note and "了吗" not in note:
            return Parsed("actions", [Action("save_note", {"text": note})])

    # ---- typing text ----
    m = re.match(r"^(?:请|帮我|麻烦)?(?:在[^，。]{1,18}?(?:里|中|内|上|里面))?\s*(?:输入|键入|打上|打出|写入|填入|填写|写上|打字|打一行字|写一行字|打一行|写一行|打一句|写一句)\s*(?:文字|内容|这段文字|这句话|一行字)?\s*[:：]?\s*(.+)$", s)
    if m:
        typed = m.group(1).strip().strip('“”"\'')
        if typed and typed not in ("文字", "内容"):
            typed = re.sub(r"^(?:文字|内容是|内容是：)\s*", "", typed)
            return Parsed("actions", [Action("type_text", {"text": typed})])

    # ---- notes already handled; time/system ----
    if re.search(r"(?:现在几点|几点钟|几点了|现在时间|现在是什么时间|报时|今天几号|今天几月几号|今天是几号|今天的日期|现在日期|今天星期几|今天周几|星期几)", compact):
        return Parsed("actions", [Action("get_time")])
    if re.search(r"(?:电脑状态|系统状态|电脑卡不卡|内存占用|内存用了多少|cpu使用率|cpu占用|电池电量|电池还剩|电脑配置|内存够不够|查看cpu)", low):
        return Parsed("actions", [Action("get_system_status")])
    if re.search(r"^(?:现在|当前)?(?:都)?(?:有哪些窗口|打开了哪些窗口|开了哪些窗口|有什么窗口|列出窗口|查看窗口)$", compact):
        return Parsed("actions", [Action("list_windows")])

    # ---- power / session ----
    if re.search(r"(?:取消关机|取消重启|停止关机)", compact):
        return Parsed("actions", [Action("system_power", {"action": "cancel_shutdown"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:把电脑|电脑)?(?:关机|关掉电脑|关闭电脑|关闭计算机)(?:吧)?", s):
        return Parsed("actions", [Action("system_power", {"action": "shutdown"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:把电脑|电脑)?(?:重启|重新启动|重启电脑|重新启动电脑)(?:吧)?", s):
        return Parsed("actions", [Action("system_power", {"action": "restart"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:把电脑|电脑)?(?:锁屏|锁定电脑|锁屏一下|锁一下屏幕)(?:吧)?", s):
        return Parsed("actions", [Action("system_power", {"action": "lock"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:让)?(?:电脑)?(?:睡眠|休眠|进入睡眠|进入休眠)(?:吧)?", s):
        return Parsed("actions", [Action("system_power", {"action": "sleep"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:注销电脑|注销|退出登录|退出账号)(?:吧)?", s):
        return Parsed("actions", [Action("system_power", {"action": "signout"})])

    # ---- volume ----
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:把(?:系统)?声音)?(?:静音|设置静音|切换静音|取消静音)(?:一下|吧)?", s):
        return Parsed("actions", [Action("adjust_volume", {"action": "mute"})])
    if re.search(r"(音量|声音|喇叭)", compact):
        if re.search(r"(静音|关闭声音|关掉声音|声音关掉)", compact):
            return Parsed("actions", [Action("adjust_volume", {"action": "mute"})])
        if re.search(r"(调大|调高|增大|加大|开大|大一点|大点|太小声|太小了|提高)", compact) and not re.search(r"(调小|调低|降低)", compact):
            steps = 10 if "最大" in compact else 2
            return Parsed("actions", [Action("adjust_volume", {"action": "up", "steps": steps})])
        if re.search(r"(调小|调低|减小|小一点|小点|关小|降低|太吵|太大了|太响)", compact) and not re.search(r"(调大|调高)", compact):
            steps = 10 if "最小" in compact else 2
            return Parsed("actions", [Action("adjust_volume", {"action": "down", "steps": steps})])
    # ---- media keys ----
    if re.search(r"(下一首|下一曲|下一首歌|切歌|换一首|换首歌|放下一首)", compact):
        return Parsed("actions", [Action("media_control", {"action": "next"})])
    if re.search(r"(上一首|上一曲|上一首歌|放上一首|回到上一首)", compact):
        return Parsed("actions", [Action("media_control", {"action": "previous"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:暂停播放音乐|暂停音乐|暂停播放|暂停|继续播放音乐|继续播放|继续音乐|继续|播放音乐|播放|放歌|继续放歌|把歌暂停|把音乐暂停)(?:一下|吧)?", s):
        return Parsed("actions", [Action("media_control", {"action": "play_pause"})])
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:停止播放音乐|停止播放|停止音乐|关掉音乐|关闭音乐)(?:吧)?", s):
        return Parsed("actions", [Action("media_control", {"action": "stop"})])

    # ---- screenshot ----
    if re.fullmatch(r"(?:请|帮我|麻烦)?(?:截屏|截图|截个图|截一张图|截个屏|屏幕截图|快速截屏)(?:一下|保存|并保存|吧|吧谢谢)?", s):
        return Parsed("actions", [Action("screenshot")])

    # ---- mouse coordinate commands ----
    m = re.match(r"^(?:请|帮我|麻烦)?(?:在屏幕上?)?\s*(单击|点击|点一下|双击|右键点击|右击|右键单击)\s*(?:屏幕|坐标|位置)?\s*[（(]?\s*(?:x\s*[=：:]\s*)?(\d{1,5})\s*[,，\s]+\s*(?:y\s*[=：:]\s*)?(\d{1,5})\s*[)）]?\s*(?:的位置)?$", s, re.IGNORECASE)
    if m:
        verb, x, y = m.group(1), int(m.group(2)), int(m.group(3))
        if verb in ("双击",):
            button, clicks = "left", 2
        elif verb in ("右键点击", "右击", "右键单击"):
            button, clicks = "right", 1
        else:
            button, clicks = "left", 1
        return Parsed("actions", [Action("click_screen", {"x": x, "y": y, "button": button, "clicks": clicks})])
    m = re.match(r"^(?:请|帮我|麻烦)?(?:把鼠标)?(?:移动到|移到|挪到|移到屏幕)\s*[（(]?\s*(\d{1,5})\s*[,，\s]+\s*(\d{1,5})\s*[)）]?\s*(?:的位置)?$", s)
    if m:
        return Parsed("actions", [Action("move_mouse", {"x": int(m.group(1)), "y": int(m.group(2))})])
    if re.search(r"(向上滚动|往上滚|向上滚|往上滚动|上滚|滚上去|滚上面)", compact):
        mnum = re.search(r"(\d+)格", compact)
        return Parsed("actions", [Action("scroll", {"amount": int(mnum.group(1)) if mnum else 5})])
    if re.search(r"(向下滚动|往下滚|向下滚|往下滚动|下滚|滚下去|滚下面)", compact):
        mnum = re.search(r"(\d+)格", compact)
        return Parsed("actions", [Action("scroll", {"amount": -(int(mnum.group(1)) if mnum else 5)})])

    # ---- focus existing window ----
    m = re.match(r"^(?:请|帮我|麻烦)?(?:把)?(?:切换到|切到|换到|回到)\s*(.+?)(?:的)?(?:窗口)?$", s)
    if m and not re.search(r"(?:下一|上一|桌面|页面|上一个|下一个)", m.group(1)):
        title = strip_punct(m.group(1))
        if title and len(title) <= 30:
            return Parsed("actions", [Action("focus_window", {"title": title})])

    # ---- keyboard shortcuts (exact normalized phrases) ----
    norm = _strip_polite(s)
    plain = norm.replace(" ", "").lower()
    shortcut_map = {
        "保存": "ctrl+s", "保存文件": "ctrl+s", "保存当前文件": "ctrl+s", "复制": "ctrl+c", "复制选中内容": "ctrl+c",
        "粘贴": "ctrl+v", "剪切": "ctrl+x", "撤销": "ctrl+z", "撤回": "ctrl+z", "重做": "ctrl+y", "全选": "ctrl+a",
        "全屏": "f11", "全屏显示": "f11", "退出全屏": "esc", "刷新": "f5", "刷新页面": "f5", "刷新浏览器": "f5",
        "关闭当前窗口": "alt+f4", "关闭这个窗口": "alt+f4", "关闭窗口": "alt+f4", "关掉当前窗口": "alt+f4", "关闭当前程序": "alt+f4",
        "切换窗口": "alt+tab", "切到下一个窗口": "alt+tab", "下一个窗口": "alt+tab", "切换到下一个窗口": "alt+tab", "切换应用程序": "alt+tab",
        "显示桌面": "minimize_all", "回到桌面": "minimize_all", "最小化所有窗口": "minimize_all", "最小化全部窗口": "minimize_all", "隐藏所有窗口": "minimize_all", "返回桌面": "minimize_all",
        "最小化当前窗口": "win+down", "最小化窗口": "win+down", "最大化当前窗口": "win+up", "最大化窗口": "win+up", "还原窗口": "win+down",
        "回车": "enter", "回车键": "enter", "按回车": "enter", "按回车键": "enter", "按确认键": "enter", "按enter": "enter", "换行": "enter", "确认输入": "enter",
        "tab": "tab", "tab键": "tab", "按tab": "tab", "制表键": "tab", "退格": "backspace", "退格键": "backspace", "删除键": "delete", "按delete": "delete", "按删除键": "delete",
        "向上翻页": "pageup", "向下翻页": "pagedown", "end键": "end", "home键": "home", "向上键": "up", "向下键": "down", "向左键": "left", "向右键": "right",
        "按上键": "up", "按下键": "down", "按左键": "left", "按右键": "right", "上方向键": "up", "下方向键": "down", "左方向键": "left", "右方向键": "right",
        "esc": "esc", "退出键": "esc", "按escape": "esc", "取消键": "esc",
    }
    if plain in shortcut_map:
        mapped = shortcut_map[plain]
        if mapped == "minimize_all":
            return Parsed("actions", [Action("press_keys", {"keys": "win+d"})])
        return Parsed("actions", [Action("press_keys", {"keys": mapped})])
    # Spoken key combinations like "按 Ctrl 加 S", "按 win 加 d", "按 ctrl shift esc".
    m = re.match(r"^(?:请|帮我|麻烦)?(?:按|按下|按住)\s*(.+)$", s)
    if m and not re.search(r"[，。,.!?！？]", m.group(1)):
        combo = _spoken_combo(m.group(1))
        if combo:
            return Parsed("actions", [Action("press_keys", {"keys": combo})])

    # ---- open / launch / visit ----
    m = re.match(r"^(?:请|帮我|麻烦|给我)?\s*(?:打开|启动|运行|开启|访问|进入|去)\s*(.+)$", s)
    if m:
        target = strip_punct(m.group(1)).strip()
        # Speech often carries a side comment: "打开我电脑里的游戏夹夹，不是这个".
        target = re.sub(r"[，,]\s*(?:不是这个|不是那个|不对|错了|好不好|可以吗|谢谢|搜不到|找不到)[^，,]*$", "", target).strip()
        target = re.sub(r"(?:你)?(?:搜不到|搜索不到|找不到)(?:吗|么|嘛)?$", "", target).strip()
        # Remove mild filler words and "on my computer" phrasing.
        target = re.sub(r"^(?:一下|那个|这个|我的)\s*", "", target)
        my_pc = re.match(r"^(?:我)?电脑(?:里的|上的|中的|里|上)?\s*$", target)
        if my_pc:
            target = "我的电脑"
        elif not target.startswith(("我的电脑", "此电脑")):
            target = re.sub(r"^(?:我)?电脑(?:里的|上的|中的|里|上)\s*", "", target).strip() or target
        target_clean = re.sub(r"(?:的)?(?:网站|网页|页面|网址)$", "", target)
        key_low = target_clean.lower().replace(" ", "")
        # Folders
        folder_target = re.sub(r"(?:文件夹|目录)$", "", target_clean)
        drive = re.fullmatch(r"([A-Za-z])\s*盘", folder_target)
        if re.search(r"(?:文件夹|目录)$", target_clean) or folder_target in FOLDER_ALIASES or folder_target.lower() in FOLDER_ALIASES or folder_target in ("回收站", "主目录", "用户目录", "个人文件夹", "桌面", "下载", "文档", "图片", "音乐", "视频"):
            if drive:
                return Parsed("actions", [Action("open_folder", {"path": drive.group(1).upper() + ":\\"})])
            return Parsed("actions", [Action("open_folder", {"path": folder_target})])
        if drive:
            return Parsed("actions", [Action("open_folder", {"path": drive.group(1).upper() + ":\\"})])
        # Known websites
        for site in SITES_BY_LEN:
            if key_low == site.lower().replace(" ", ""):
                return Parsed("actions", [Action("open_url", {"url": SITES[site]})])
        if re.match(r"^https?://", target_clean, re.IGNORECASE):
            return Parsed("actions", [Action("open_url", {"url": target_clean})])
        if re.fullmatch(r"(?:www\.)?[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)+(?:/[^\s]*)?", target_clean):
            return Parsed("actions", [Action("open_url", {"url": target_clean if re.match(r"^https?://", target_clean, re.I) else "https://" + target_clean})])
        # Otherwise it's an installed application / system page.
        app = target_clean
        app = re.sub(r"(?:软件|应用程序|应用|程序)$", "", app).strip() or target_clean
        if re.search(r"(?:搜索|搜一下|搜|找)", target):
            # e.g. "打开浏览器搜索xxx" — let web search handle it.
            mm = re.search(r"(?:搜索|搜一下|搜|找)\s*(.+)$", target)
            if mm:
                return Parsed("actions", [Action("search_web", {"query": strip_punct(mm.group(1))})])
        return Parsed("actions", [Action("open_app", {"name": app})])

    # ---- spoken app name + complaint, e.g. "游戏佳将你搜索不到吗？" ----
    mc = re.match(r"^(.+?)(?:你)?(?:搜不到|搜索不到|找不到)(?:吗|么|嘛)?$", s)
    if mc:
        cand = strip_punct(mc.group(1)).strip()
        cand = re.sub(r"^(?:我)?电脑[里的上中]*", "", cand).strip()
        if 1 <= len(cand) <= 12 and not re.search(r"[，,。!?！？]", cand):
            try:
                from app_index import get_index
                if get_index().best(cand) is not None:
                    return Parsed("actions", [Action("open_app", {"name": cand})])
            except Exception:
                pass
    return Parsed("none")


def _spoken_combo(phrase: str) -> str | None:
    """Translate spoken key combos ('ctrl 加 s') to canonical tokens when fully recognized."""
    phrase = phrase.strip().lower()
    phrase = phrase.replace("＋", "+").replace("加号", "+").replace("加", "+").replace("然后", "+").replace("再按", "+")
    phrase = re.sub(r"[，,]", " ", phrase)
    # Glue single-letter keys spoken with spaces around plus signs.
    phrase = re.sub(r"([a-z0-9]+)\s*键", r"\1", phrase)
    phrase = re.sub(r"\s*\+\s*", "+", phrase)
    tokens = [t.strip() for t in re.split(r"\+|\s+", phrase) if t.strip()]
    if not tokens or len(tokens) > 4:
        return None
    aliases = {"控制": "ctrl", "控制键": "ctrl", "ctrl键": "ctrl", "control": "ctrl", "ctrl": "ctrl", "alt键": "alt", "shift键": "shift", "shift": "shift", "win键": "win", "windows键": "win", "win": "win", "windows": "win", "选项": "alt"}
    out: list[str] = []
    for t in tokens:
        t = re.sub(r"键$", "", t)
        t = aliases.get(t, t)
        if t == "空格" or t == "空格键":
            t = "space"
        elif t in ("回车", "回车键", "return"):
            t = "enter"
        single = len(t) == 1 and (t.isalnum() or t in "+-")
        if (t not in KEY_NAMES and not single) or t in ("volumeup", "volumedown", "volumemute", "media_play_pause", "media_next", "media_previous"):
            return None
        out.append(t)
    return "+".join(out)
