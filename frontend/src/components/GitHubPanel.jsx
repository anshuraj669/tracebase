import { useEffect, useState } from 'react'
import { api } from '../api'
import Icon from './Icon'

// "Connect a GitHub repository": an admin links their GitHub account once, then picks repos. Tracebase clones each
// one, indexes it like any repo (as github/owner/repo) and pulls it again every 15 minutes.
export default function GitHubPanel({ me, notice, onChange }) {
  const [st, setSt] = useState(null)
  const [err, setErr] = useState(notice?.error || null)
  const [ok, setOk] = useState(notice?.github === 'connected' ? 'GitHub is connected. Pick the repositories Tracebase should read.' : null)
  const [busy, setBusy] = useState(false)
  const isAdmin = !me || me.role === 'admin'

  const load = () => api.github().then(setSt).catch((e) => setErr(e.message))
  useEffect(() => { load() }, [])
  // while a clone runs, check every few seconds
  const cloning = st?.repos?.some((r) => r.status === 'cloning')
  useEffect(() => {
    if (!cloning) return
    const t = setInterval(() => { load(); onChange?.() }, 3000)
    return () => clearInterval(t)
  }, [cloning])

  if (!st || !st.enabled) {
    if (st && isAdmin) {
      return (
        <div className="card panel note-card small">
          <b>Connect GitHub repositories</b>: turn it on by creating a GitHub OAuth App and setting <code>GITHUB_CLIENT_ID</code>, <code>GITHUB_CLIENT_SECRET</code> and <code>PUBLIC_URL</code> on the server (see the deploy guide).
        </div>
      )
    }
    return null
  }

  const connect = async () => {
    setBusy(true)
    setErr(null)
    try { location.href = (await api.githubConnect()).url } catch (e) { setErr(e.message); setBusy(false) }
  }
  const act = async (fn, after) => {
    setErr(null)
    try { await fn(); after && setOk(after); await load(); onChange?.() } catch (e) { setErr(e.message) }
  }

  return (
    <div className="card panel gh-panel">
      <div className="phead">
        <h3><Icon name="github" /> GitHub repositories</h3>
        {isAdmin && st.account && (
          <span className="muted small">
            Connected as <b>@{st.account.login}</b> ·{' '}
            <button className="link-btn" onClick={() => confirm('Disconnect your GitHub account? Connected repos stop syncing until you connect again.') && act(api.githubDisconnect, 'GitHub account disconnected.')}>Disconnect</button>
          </span>
        )}
      </div>
      {ok && <div className="okbox small">{ok}</div>}
      {err && <div className="error">{err}</div>}

      {isAdmin && !st.account && (
        <div className="gh-connect">
          <p className="muted">Connect your GitHub account, then choose which repositories Tracebase should read. It clones them here, indexes the code for search and Log Detective, and pulls new commits every 15 minutes. Private repos work too.</p>
          <button className="gh-btn" onClick={connect} disabled={busy}><Icon name="github" /> {busy ? 'Opening GitHub…' : 'Connect GitHub'}</button>
        </div>
      )}

      {st.repos.length > 0 && (
        <div className="list">
          {st.repos.map((r) => (
            <div key={r.full_name} className="row gh-row">
              <div className="err-main">
                <b>{r.full_name} {r.private && <span className="badge">private</span>}</b>
                <span className="muted small">
                  {r.status === 'cloning' && <><span className="spin" /> Cloning and indexing…</>}
                  {r.status === 'ready' && <>Indexed as <code>{r.name}</code> · {r.default_branch} @ {r.head} · synced {r.last_sync_at?.slice(0, 16).replace('T', ' ')}</>}
                  {r.status === 'error' && <span className="bad">Sync failed: {r.last_error}</span>}
                </span>
              </div>
              {isAdmin && <button onClick={() => act(() => api.githubSync(r.full_name), `Syncing ${r.full_name}…`)}>Sync now</button>}
              {isAdmin && <button className="danger-link" onClick={() => confirm(`Disconnect ${r.full_name}? Its clone and code index are deleted here (nothing changes on GitHub).`) && act(() => api.githubRemove(r.full_name), `${r.full_name} disconnected.`)}>Remove</button>}
            </div>
          ))}
        </div>
      )}

      {isAdmin && st.account && <Picker onAdd={(full) => act(() => api.githubAdd(full), `Connecting ${full}: cloning and indexing it now.`)} />}
    </div>
  )
}

function Picker({ onAdd }) {
  const [q, setQ] = useState('')
  const [list, setList] = useState(null)
  const [err, setErr] = useState(null)
  const [open, setOpen] = useState(false)
  const load = () => { setErr(null); api.githubAvailable().then(setList).catch((e) => setErr(e.message)) }
  useEffect(() => { if (open && !list) load() }, [open])
  const shown = (list || []).filter((r) => r.full_name.toLowerCase().includes(q.trim().toLowerCase()))
  const typed = /^[\w.-]+\/[\w.-]+$/.test(q.trim()) && !shown.some((r) => r.full_name.toLowerCase() === q.trim().toLowerCase())

  if (!open) return <div><button className="primary btn" onClick={() => setOpen(true)}>+ Add a repository</button></div>
  return (
    <div className="gh-picker">
      <input autoFocus value={q} onChange={(e) => setQ(e.target.value)} placeholder="Search your repositories, or type owner/repo" />
      {err && <div className="error">{err}</div>}
      {!list && !err && <p className="muted small"><span className="spin" /> Loading your repositories…</p>}
      <div className="list gh-list">
        {typed && (
          <div className="row gh-row"><div className="err-main"><b>{q.trim()}</b><span className="muted small">a repository you can read on GitHub</span></div>
            <button className="primary" onClick={() => { onAdd(q.trim()); setQ('') }}>Connect</button></div>
        )}
        {shown.slice(0, 50).map((r) => (
          <div key={r.full_name} className="row gh-row">
            <div className="err-main">
              <b>{r.full_name} {r.private && <span className="badge">private</span>}</b>
              <span className="muted small">{[r.language, r.description, r.pushed_at && `pushed ${r.pushed_at.slice(0, 10)}`].filter(Boolean).join(' · ')}</span>
            </div>
            {r.connected
              ? <span className="muted small">Connected</span>
              : <button className="primary" onClick={() => { onAdd(r.full_name); setList(list.map((x) => x === r ? { ...x, connected: true } : x)) }}>Connect</button>}
          </div>
        ))}
        {list && !shown.length && !typed && <p className="muted pad small">No repositories match. Type owner/repo to connect one by name.</p>}
      </div>
      <div><button className="link-btn" onClick={() => setOpen(false)}>Done</button></div>
    </div>
  )
}
