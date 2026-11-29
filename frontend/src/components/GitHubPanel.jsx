import { useEffect, useState } from 'react'
import { api } from '../api'
import Icon from './Icon'

// Add code from GitHub, with nothing to set up: paste a link (public repos work right away); for private ones,
// "Connect GitHub" (one click, when the server has its OAuth App) or a read-only token made on GitHub.
// Tracebase clones each repo, indexes it, and pulls new commits every 15 minutes.
export default function GitHubPanel({ me, notice, onChange }) {
  const [st, setSt] = useState(null)
  const [err, setErr] = useState(notice?.error || null)
  const [ok, setOk] = useState(notice?.github === 'connected' ? 'GitHub is connected: your private repositories can be added now.' : null)
  const [url, setUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [showToken, setShowToken] = useState(false)
  const [browse, setBrowse] = useState(false)

  const load = () => api.github().then(setSt).catch((e) => setErr(e.message))
  useEffect(() => { load() }, [])
  const cloning = st?.repos?.some((r) => r.status === 'cloning')
  useEffect(() => {
    if (!cloning) return
    const t = setInterval(() => { load(); onChange?.() }, 3000)
    return () => clearInterval(t)
  }, [cloning])

  if (!st) return null
  if (!st.admin && !st.repos.length) return null

  const run = async (fn, msg) => {
    setErr(null); setOk(null); setBusy(true)
    try { const r = await fn(); if (msg) setOk(typeof msg === 'function' ? msg(r) : msg); await load(); onChange?.() } catch (e) { setErr(e.message) } finally { setBusy(false) }
  }
  const add = (full) => run(() => api.githubAdd(full), `Adding ${full}: cloning and indexing it now. It shows up below in a moment.`)
  const connect = async () => {
    setBusy(true); setErr(null)
    try { location.href = (await api.githubConnect()).url } catch (e) { setErr(e.message); setBusy(false) }
  }

  return (
    <div className="card panel gh-panel">
      <div className="phead">
        <h3><Icon name="github" /> Add code from GitHub</h3>
        {st.admin && st.account && (
          <span className="muted small">
            Connected as <b>@{st.account.login}</b> ·{' '}
            <button className="link-btn" onClick={() => confirm('Disconnect your GitHub account? Private repos you added stop syncing until you connect again.') && run(api.githubDisconnect, 'GitHub account disconnected.')}>Disconnect</button>
          </span>
        )}
      </div>
      {ok && <div className="okbox small">{ok}</div>}
      {err && <div className="error">{err}</div>}

      {st.admin && (
        <>
          <form className="gh-add" onSubmit={(e) => { e.preventDefault(); if (url.trim()) { add(url.trim()); setUrl('') } }}>
            <input value={url} onChange={(e) => setUrl(e.target.value)} placeholder="Paste a GitHub link, e.g. https://github.com/acme/shop-api" aria-label="GitHub repository" />
            <button className="primary btn" disabled={busy || !url.trim()}>Connect</button>
          </form>
          <p className="muted small gh-hint">
            Public repositories work right away.
            {st.account
              ? <> Private ones too: you're connected to GitHub. <button className="link-btn" onClick={() => setBrowse(!browse)}>{browse ? 'Hide your repositories' : 'Browse your repositories'}</button></>
              : <> For private ones, connect your GitHub account once:</>}
          </p>

          {!st.account && (
            <div className="gh-private">
              {st.oauth && <button className="gh-btn" onClick={connect} disabled={busy}><Icon name="github" /> Connect GitHub</button>}
              <button className={st.oauth ? 'link-btn' : 'gh-btn'} onClick={() => setShowToken(!showToken)}>
                {!st.oauth && <Icon name="github" />} {st.oauth ? 'or use a GitHub token' : 'Connect with a GitHub token'}
              </button>
            </div>
          )}
          {!st.account && showToken && <TokenForm url={st.token_url} busy={busy} onSave={(t) => run(() => api.githubToken(t), (a) => `Connected as @${a.login}. Paste a private repository's link above, or browse your repositories.`).then(() => setBrowse(true))} />}
          {st.account && browse && <Picker onAdd={add} />}
          {st.server_admin && !st.oauth && (
            <p className="muted small">Server admin: register one GitHub OAuth App for this server and everyone gets one-click <b>Connect GitHub</b> and <b>Continue with GitHub</b> (deploy guide → Continue with GitHub). Nobody else needs to set anything up.</p>
          )}
        </>
      )}

      {st.repos.length > 0 && (
        <div className="list">
          {st.repos.map((r) => (
            <div key={r.full_name} className="row gh-row">
              <div className="err-main">
                <b>{r.full_name} {r.private && <span className="badge">private</span>}</b>
                <span className="muted small">
                  {r.status === 'cloning' && <><span className="spin" /> Cloning and indexing…</>}
                  {r.status === 'ready' && <>{r.default_branch} @ {r.head} · synced {r.last_sync_at?.slice(0, 16).replace('T', ' ')} · new commits are pulled every 15 minutes</>}
                  {r.status === 'error' && <span className="bad">Sync failed: {r.last_error}</span>}
                </span>
              </div>
              {st.admin && <button onClick={() => run(() => api.githubSync(r.full_name), `Syncing ${r.full_name}…`)}>Sync now</button>}
              {st.admin && <button className="danger-link" onClick={() => confirm(`Remove ${r.full_name}? Its copy and code index are deleted here (nothing changes on GitHub).`) && run(() => api.githubRemove(r.full_name), `${r.full_name} removed.`)}>Remove</button>}
            </div>
          ))}
        </div>
      )}
    </div>
  )
}

function TokenForm({ url, busy, onSave }) {
  const [token, setToken] = useState('')
  return (
    <form className="gh-token" onSubmit={(e) => { e.preventDefault(); onSave(token.trim()); setToken('') }}>
      <ol>
        <li><a href={url} target="_blank" rel="noreferrer"><b>Create a read-only token on GitHub ↗</b></a> (it opens pre-filled: read access to code only). Pick the repositories it may read, then click <b>Generate token</b>.</li>
        <li>Paste it here. It's checked with GitHub and stored encrypted; Tracebase only uses it to read those repositories.</li>
      </ol>
      <div className="gh-add">
        <input type="password" value={token} onChange={(e) => setToken(e.target.value)} placeholder="github_pat_…" aria-label="GitHub token" autoComplete="off" />
        <button className="primary btn" disabled={busy || !token.trim()}>Save token</button>
      </div>
    </form>
  )
}

function Picker({ onAdd }) {
  const [q, setQ] = useState('')
  const [list, setList] = useState(null)
  const [err, setErr] = useState(null)
  useEffect(() => { api.githubAvailable().then(setList).catch((e) => setErr(e.message)) }, [])
  const shown = (list || []).filter((r) => r.full_name.toLowerCase().includes(q.trim().toLowerCase()))
  return (
    <div className="gh-picker">
      <input autoFocus value={q} onChange={(e) => setQ(e.target.value)} placeholder="Filter your repositories" />
      {err && <div className="error">{err}</div>}
      {!list && !err && <p className="muted small"><span className="spin" /> Loading your repositories…</p>}
      <div className="list gh-list">
        {shown.slice(0, 50).map((r) => (
          <div key={r.full_name} className="row gh-row">
            <div className="err-main">
              <b>{r.full_name} {r.private && <span className="badge">private</span>}</b>
              <span className="muted small">{[r.language, r.description, r.pushed_at && `pushed ${r.pushed_at.slice(0, 10)}`].filter(Boolean).join(' · ')}</span>
            </div>
            {r.connected
              ? <span className="muted small">Added</span>
              : <button className="primary" onClick={() => { onAdd(r.full_name); setList(list.map((x) => x === r ? { ...x, connected: true } : x)) }}>Add</button>}
          </div>
        ))}
        {list && !shown.length && <p className="muted pad small">No repositories match.</p>}
      </div>
    </div>
  )
}
