// NEXA voice interjection bridge. NEXA adds this file only to its per-task
// headless DSH process with --patch; it is not installed in a DSH profile.
// It forwards an authenticated loopback request to the real Agent.steer().
import http from 'node:http'
import fs from 'node:fs'
import path from 'node:path'
import { randomUUID } from 'node:crypto'

export const name = 'nexa-voice-steer'
export const inject = ['agents']

export function apply(ctx, config) {
  let main = null
  const findMain = () => {
    const agents = ctx.agents.list()
    if (config.sessionId) {
      const exact = agents.find(a => a.id === config.sessionId)
      if (exact) return exact
    }
    return agents.find(a => a.status === 'running') || agents[0] || null
  }
  ctx.on('agent/created', payload => {
    if (!main && payload && payload.agent && !payload.agent.session?.parentSession) main = payload.agent
  })
  const sendJson = (res, status, value) => {
    const body = JSON.stringify(value)
    res.writeHead(status, { 'Content-Type': 'application/json', 'Content-Length': Buffer.byteLength(body) })
    res.end(body)
  }
  const server = http.createServer((req, res) => {
    if (req.method !== 'POST' || req.url !== '/steer') return sendJson(res, 404, { ok: false, error: 'not-found' })
    if (req.headers.authorization !== 'Bearer ' + config.token) return sendJson(res, 403, { ok: false, error: 'forbidden' })
    let size = 0
    const chunks = []
    req.on('data', chunk => {
      size += chunk.length
      if (size > 16384) { res.writeHead(413); req.destroy(); return }
      chunks.push(chunk)
    })
    req.on('end', () => {
      try {
        const input = JSON.parse(Buffer.concat(chunks).toString('utf8'))
        const text = typeof input.text === 'string' ? input.text.trim() : ''
        if (!text) return sendJson(res, 400, { ok: false, error: 'empty' })
        let agent = main
        if (config.sessionId && ctx.agents.get(config.sessionId)) agent = ctx.agents.get(config.sessionId)
        if (!agent || !agent.steer) agent = findMain()
        if (!agent) return sendJson(res, 409, { ok: false, error: 'no-agent' })
        if (agent.status !== 'running') return sendJson(res, 409, { ok: false, error: 'not-running', sessionId: agent.id })
        const message = Object.freeze({
          id: randomUUID(), role: 'user', content: Object.freeze([Object.freeze({ type: 'text', text })]),
          source: Object.freeze({ kind: 'user' }),
        })
        agent.steer(message)
        return sendJson(res, 200, { ok: true, id: message.id, sessionId: agent.id })
      } catch (error) {
        return sendJson(res, 500, { ok: false, error: String(error && error.message || error) })
      }
    })
  })
  ctx.effect(() => {
    server.on('error', error => { try { fs.appendFileSync(config.endpoint + '.err', String(error && error.stack || error)) } catch {} })
    server.listen(0, '127.0.0.1', () => {
      const tmp = config.endpoint + '.' + process.pid + '.tmp'
      fs.writeFileSync(tmp, JSON.stringify({ port: server.address().port, pid: process.pid }))
      fs.renameSync(tmp, config.endpoint)
    })
    return () => {
      try { server.closeAllConnections?.() } catch {}
      try { server.close() } catch {}
      try { fs.rmSync(config.endpoint, { force: true }) } catch {}
    }
  })
}
