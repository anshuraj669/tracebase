import { useEffect, useState } from 'react'
import { api, workspace } from '../api'

// A workspace's people: its admins invite developers by email and choose what each one sees.
export default function WorkspacePage({ me }) {
  const [info, setInfo] = useState(null)
  const [err, setErr] = useState(null)
  const [ok, setOk] = useState(null)
  const load = () => api.workspaceInfo().then(setInfo).catch((e) => setErr(e.message))
  useEffect(() => { load() }, [])
  if (!info) return err ? <div className="error">{err}</div> : <p className="muted">Loading…</p>

  const admin = info.role === 'admin'
  const org = info.kind === 'org'
  const act = async (fn, msg) => {
    setErr(null); setOk(null)
    try { const r = await fn(); setOk(typeof msg === 'function' ? msg(r) : msg); await load() } catch (e) { setErr(e.message) }
  }
  const access = (m) => {
    const v = prompt(`What can ${m.name || m.email} see in ${info.name}? Projects and repositories, comma-separated (patterns like acme/* work; * = everything):`, m.repos.join(', '))
    if (v === null) return
    act(() => api.setWorkspaceMember(m.name, m.role, v.split(',').map((x) => x.trim()).filter(Boolean)), `Updated ${m.name}.`)
  }
  const leave = () => {
    if (!confirm(`Leave ${info.name}? You'll lose access to its repositories and errors.`)) return
    act(async () => { await api.removeWorkspaceMember(me.name); workspace.set(''); location.reload() }, '')
  }
  const remove = () => {
    const typed = prompt(`This deletes ${info.name} and everything in it (projects, logs, errors, connected repositories) for everyone. Type ${info.slug} to confirm:`)
    if (typed === null) return
    act(async () => { await api.deleteWorkspace(typed.trim()); workspace.set(''); location.reload() }, '')
  }

  return (
    <div>
      <p className="muted lead">
        {org
          ? <>An organization: its admins invite developers and choose what each one can see. Everything here (projects, logs, errors, repositories) is private to its members.</>
          : <>Your personal workspace: private to you. To work with others, create an organization from the workspace menu (top left) and invite them there.</>}
      </p>
      {ok && <div className="okbox small">{ok}</div>}
      {err && <div className="error">{err}</div>}

      <div className="card panel ws-head">
        <div>
          <h3>{info.name} <span className="badge">{org ? 'organization' : 'personal'}</span></h3>
          <span className="muted small">You're {admin ? 'an admin' : 'a member'} · address <code>{info.slug}</code></span>
        </div>
        {admin && <button onClick={() => { const n = prompt('Workspace name:', info.name); if (n) act(() => api.renameWorkspace(n), 'Renamed.') }}>Rename</button>}
        {org && <button onClick={leave}>Leave</button>}
      </div>

      {admin && org && <Invite onSend={(email, role, repos) => act(() => api.inviteToWorkspace(email, role, repos),
        (r) => r.added ? `${email} already has an account: added to ${info.name} now.` : `Invited ${email}. They join as soon as they sign in with that email (Google or GitHub).`)} />}

      {admin && (
        <div className="card list">
          <div className="phead pad"><h3>Members</h3><span className="muted small">{info.members.length}</span></div>
          {info.members.map((m) => (
            <div key={m.name} className="row member-row">
              <div className="err-main">
                <b>{m.name} {m.role === 'admin' && <span className="badge">admin</span>} {me?.name === m.name && <span className="muted small">(you)</span>}</b>
                <span className="muted small">{m.email || '–'} · sees {m.repos.join(', ')} · {m.last_seen ? `last seen ${m.last_seen.slice(0, 16)}` : 'not signed in yet'}</span>
              </div>
              {org && <button onClick={() => act(() => api.setWorkspaceMember(m.name, m.role === 'admin' ? 'member' : 'admin', m.repos), `${m.name} is now ${m.role === 'admin' ? 'a member' : 'an admin'}.`)}>{m.role === 'admin' ? 'Make member' : 'Make admin'}</button>}
              {org && m.role !== 'admin' && <button onClick={() => access(m)}>Access</button>}
              {org && me?.name !== m.name && <button className="danger-link" onClick={() => confirm(`Remove ${m.name} from ${info.name}?`) && act(() => api.removeWorkspaceMember(m.name), `Removed ${m.name}.`)}>Remove</button>}
            </div>
          ))}
          {info.invites.length > 0 && <div className="phead pad"><h3>Invited, not signed in yet</h3></div>}
          {info.invites.map((i) => (
            <div key={i.email} className="row member-row">
              <div className="err-main"><b>{i.email} {i.role === 'admin' && <span className="badge">admin</span>}</b><span className="muted small">sees {i.repos.join(', ')} · invited by {i.invited_by}</span></div>
              <button className="danger-link" onClick={() => act(() => api.cancelInvite(i.email), `Invite for ${i.email} cancelled.`)}>Cancel invite</button>
            </div>
          ))}
        </div>
      )}

      {admin && org && (
        <div className="card panel danger-zone">
          <b>Delete this organization</b>
          <span className="muted small">Deletes its projects, logs, errors and connected repositories for everyone. This can't be undone.</span>
          <div><button className="danger-link" onClick={remove}>Delete {info.name}…</button></div>
        </div>
      )}
    </div>
  )
}

function Invite({ onSend }) {
  const [email, setEmail] = useState('')
  const [repos, setRepos] = useState('*')
  const [admin, setAdmin] = useState(false)
  const submit = (e) => {
    e.preventDefault()
    onSend(email.trim(), admin ? 'admin' : 'member', repos.split(',').map((x) => x.trim()).filter(Boolean))
    setEmail(''); setRepos('*'); setAdmin(false)
  }
  return (
    <form className="card panel invite" onSubmit={submit}>
      <div className="phead"><h3>Invite a developer</h3></div>
      <div className="invite-grid">
        <label className="fld"><span>Email (their Google or GitHub account)</span><input type="email" required value={email} onChange={(e) => setEmail(e.target.value)} placeholder="priya@company.com" /></label>
        <label className="fld"><span>Can see <span className="muted small">(projects and repos, comma-separated; * = all)</span></span><input value={repos} onChange={(e) => setRepos(e.target.value)} placeholder="web, acme/*" /></label>
      </div>
      <label className="check"><input type="checkbox" checked={admin} onChange={(e) => setAdmin(e.target.checked)} /> Admin (can invite people, connect projects and repositories)</label>
      <div><button className="primary btn" disabled={!email.trim()}>Send invite</button></div>
    </form>
  )
}
