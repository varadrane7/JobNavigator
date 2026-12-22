import React, { useState, useEffect, useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'
import { useToasts, ToastStack } from '../Toast'
import { Button, Card, HeaderRow, Helper, Link, Mono, PageTitle, SearchInput, Select, Tag, scoreTone } from '../ui'
import { useLoad, ListState, Tabs, History, NeedsYou, useApprovals, listOf, copyText as copy } from '../outreach'
import { PostCard } from '../PostCard'
import { agoShort, tzDateKey } from '../time'
import '../theme.css'

// People (Muse owns it): everyone to contact, contacted or talking, the hiring posts, and the profiles
// kept out. Muse finds people (muse_queue, add_lead over the connector); older leads came from the removed
// lead scout and curator. Each lead moves new → requested → connected → messaged → replied → referral,
// and comes back as "due" when a step has waited too long.

const KIND = {
  hiring_post: ['Hiring post', 'accent'], project_fit: ['Project fit', 'accent'], alumni: ['Alumni', 'good'],
  founder: ['Founder', 'accent'], job: ['For a Today pick', 'neutral'], network: ['Good company', 'neutral'],
}
const ROLE = { founder: 'Founder', hiring_manager: 'Hiring manager', recruiter: 'Recruiter', engineer: 'Engineer', other: '' }
const STATUS = [['new', 'New'], ['requested', 'Requested'], ['connected', 'Connected'], ['messaged', 'Messaged'],
  ['replied', 'Replied'], ['referral', 'Referral'], ['snoozed', 'Snoozed'], ['skip', 'Skip']]
const NEXT = { new: ['requested', 'Sent request'], requested: ['connected', 'Accepted'], connected: ['messaged', 'Messaged'],
  messaged: ['replied', 'Replied'], replied: ['referral', 'Got referral'] }
// which tab each lead status shows on ("contacted" is the old name of "requested")
const GROUP = { new: 'new', requested: 'invited', contacted: 'invited', connected: 'contacted', messaged: 'contacted',
  replied: 'talking', referral: 'talking', skip: 'closed', snoozed: 'closed' }
// one request per group, so a long list of one kind never pushes another past the API's row limit
const FETCH = ['new', 'requested,contacted,connected,messaged', 'replied,referral', 'skip,snoozed']
const DEGREE = { 1: '1st', 2: '2nd', 3: '3rd+' }
// Who the person is to you, from evidence only (backend/curator/audience.py), in the order the lists use.
export const AUDIENCE = { alum: ['Alum', 'good'], ex_colleague: ['Ex-colleague', 'good'], engineer: ['Engineer', 'accent'],
  recruiter: ['Recruiter', 'accent'], post: ['Hiring post', 'neutral'], hiring_manager: ['Hiring manager', 'neutral'] }
const AUDIENCE_RANK = { alum: 0, ex_colleague: 1, engineer: 2, recruiter: 3, post: 4, hiring_manager: 5 }
const audienceRank = (c) => AUDIENCE_RANK[c.audience] ?? 6
// E-Verify is shown, never used: yes / no / unknown, unknown drawn neutral and quiet.
export const EVERIFY = { yes: ['E-Verify: yes', 'good'], no: ['E-Verify: no', 'warn'], unknown: ['E-Verify: unknown', 'neutral'] }

function SessionChip({ which, s, onRefresh }) {
  if (!s) return null
  const cooling = s.cooling_until ? new Date(s.cooling_until) : null
  const spent = s.used >= s.cap
  const tone = cooling ? 'bad' : spent ? 'warn' : 'good'
  const text = cooling ? `cooling until ${cooling.toLocaleTimeString([], { hour: 'numeric', minute: '2-digit' })}` : `${s.used}/${s.cap} today`
  return (
    <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
      <Tag tone={tone} title={which === 'mock' ? 'LinkedIn searches used today on the mock (fake) account, which does the searching' : 'LinkedIn searches used today on your real account (only when the mock one is throttled, and for 2nd/3rd checks)'}>{which === 'mock' ? 'Mock account' : 'Your account'} · {text}</Tag>
      {cooling && <Button size="xs" variant="ghost" onClick={onRefresh} title="Sign this session in again (Settings › LinkedIn)">Refresh</Button>}
    </span>
  )
}

// Connection requests sent today against the daily cap (backend/curator/invites.py). Sending is by hand in
// LinkedIn, so going over is recorded and shown, never blocked.
export function InviteChip({ inv }) {
  if (!inv) return null
  const over = inv.over_cap_by > 0
  const tone = over ? 'bad' : inv.remaining === 0 ? 'warn' : 'good'
  const text = over ? `${inv.sent_today}/${inv.cap} invites today · over cap by ${inv.over_cap_by}` : `${inv.sent_today}/${inv.cap} invites today`
  const carried = inv.carried > 0 ? ` ${inv.carried} more new lead${inv.carried === 1 ? ' is' : 's are'} carried to tomorrow.` : ''
  return <Tag tone={tone} title={`Connection requests you sent today (daily cap ${inv.cap}, set in Settings). Only ${inv.cap} new leads show as Due each day; the rest wait for tomorrow.${carried}`}>{text}</Tag>
}

const daysSince = (iso) => (iso ? Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 86400000)) : null)
// One line on why this person is on the Due list: the step that is waiting.
function dueReason(c) {
  const d = daysSince(c.last_action_at || c.found_on)
  const ago = d == null ? '' : ` ${d} day${d === 1 ? '' : 's'} ago`
  if (c.status === 'new') return 'New lead: send a connection request.'
  if (c.follow_up?.due && !c.follow_up.closed) return `Sent${ago}, no answer: ${c.follow_up.label}. Send it, then press "Follow-up sent". A reply or acceptance ends the sequence.`
  if (c.status === 'requested') return `Request sent${ago}, no answer. Accepted on LinkedIn? Press Accepted. Otherwise drop it.`
  if (c.status === 'connected') return `Accepted${ago}: send one message with one ask.`
  if (c.status === 'messaged') return `Messaged${ago}, no reply: nudge once, or drop it.`
  if (c.status === 'snoozed') return 'Snooze is over: decide now.'
  return null
}

function LeadCard({ c, onStatus, onFollowUp, onDraft, canDraft, push }) {
  const [open, setOpen] = useState(false)
  const [label, tone] = KIND[c.lead_kind] || [c.lead_kind || 'Lead', 'neutral']
  const next = NEXT[c.status]
  const done = c.status === 'skip' || c.status === 'referral'
  const followDue = c.follow_up?.due && !c.follow_up.closed
  const statusLabel = STATUS.find(([k]) => k === (c.status === 'contacted' ? 'requested' : c.status))?.[1] || c.status
  const lastStep = c.last_action_at ? `${statusLabel} ${agoShort(c.last_action_at)} ago` : c.found_on ? `found ${agoShort(c.found_on)} ago` : ''
  const overdue = c.next_action_at && c.next_action_at.slice(0, 10) <= tzDateKey()
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 6, padding: '8px 14px', opacity: done ? 0.6 : 1 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0, flexWrap: 'wrap' }}>
        <div style={{ minWidth: 0, flex: '1 1 260px', display: 'flex', gap: 8, alignItems: 'baseline', flexWrap: 'wrap' }}>
          <Link href={c.linkedin_url} target="_blank" rel="noreferrer">{c.name}</Link>
          <Helper size="xs" title={c.title || ''}>{[c.title, c.company].filter(Boolean).join(' · ')}</Helper>
        </div>
        <Helper size="xs" style={overdue || followDue ? { color: 'var(--warn)' } : undefined}>
          {[lastStep, c.next_action_at && `next ${c.next_action_at.slice(0, 10)}`].filter(Boolean).join(' · ')}
        </Helper>
        {c.follow_up && !c.follow_up.closed ? <Tag tone={c.follow_up.due ? 'warn' : 'neutral'} title="Follow-ups go out at set days after your first contact, then the lead is closed">{c.follow_up.label}</Tag> : null}
        {c.send_today ? <Tag tone="good" title="Within today's invite cap">Send today</Tag> : null}
        {next && <Button size="xs" variant="primary" onClick={() => onStatus(c, next[0])}>{next[1]}</Button>}
        {followDue && <Button size="xs" variant="primary" onClick={() => onFollowUp(c)} title="Records that you sent follow-up text; it does not count as an invite">Follow-up sent</Button>}
        <Select value={c.status === 'contacted' ? 'requested' : c.status} options={STATUS} onPick={(v) => onStatus(c, v)} width="120px" ariaLabel="Lead status" />
        <Button size="xs" variant="ghost" onClick={() => setOpen((v) => !v)} ariaLabel={`Details of ${c.name}`}>{open ? 'Less ▴' : 'Details ▾'}</Button>
      </div>
      {open && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 6, overflowWrap: 'anywhere' }}>
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
            {c.score != null && <Tag tone={scoreTone(c.score)} title="How worth your time (curator model)">{c.score}</Tag>}
            <Tag tone={tone}>{label}</Tag>
            {AUDIENCE[c.audience] ? <Tag tone={AUDIENCE[c.audience][1]} title="Who this person is to you, from their card">{AUDIENCE[c.audience][0]}</Tag> : null}
            {ROLE[c.kind] ? <Tag tone="neutral">{ROLE[c.kind]}</Tag> : null}
            {c.everify ? <Tag tone={EVERIFY[c.everify]?.[1] || 'neutral'} title="Whether the company says it uses E-Verify. Shown only; it changes no score or order.">{(EVERIFY[c.everify] || EVERIFY.unknown)[0]}</Tag> : null}
            {c.note_manual ? <Tag tone="warn" title={c.note_issue || 'No usable note could be drafted'}>Write note by hand</Tag> : null}
            {c.degree ? <Tag tone={c.degree === 2 ? 'good' : 'neutral'} title="Distance in your own network">{DEGREE[c.degree]}</Tag> : null}
            <Helper size="xs">{[c.location, c.found_on && `found ${agoShort(c.found_on)} ago`, c.source && `via ${c.source.replace('_', ' ')}`].filter(Boolean).join(' · ')}</Helper>
          </div>
          {dueReason(c) && (overdue || followDue) && <Helper size="xs" style={{ color: 'var(--warn)' }}>{dueReason(c)}</Helper>}
          {c.why && <Helper size="xs">{c.why}</Helper>}
          {c.email && <Helper size="xs" mono>{c.email}</Helper>}
          {(c.talking_points || []).map((t, i) => <Helper key={i} size="xs">• {t}</Helper>)}
          {c.note && <Helper size="xs" style={{ whiteSpace: 'pre-wrap' }}><b>Note:</b> {c.note}</Helper>}
          {c.message_draft && <Helper size="xs" style={{ whiteSpace: 'pre-wrap' }}><b>Message:</b> {c.message_draft}</Helper>}
          {c.email_draft && <Helper size="xs" style={{ whiteSpace: 'pre-wrap' }}><b>Email draft:</b> {c.email_draft}</Helper>}
          {c.evidence && <Helper size="xs" style={{ whiteSpace: 'pre-wrap', opacity: 0.8 }}><b>Found from:</b> {c.evidence}</Helper>}
          <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
            {c.note && <Button size="xs" variant="ghost" onClick={() => copy(c.note, push, 'Connection note')}>Copy note</Button>}
            {c.message_draft && <Button size="xs" variant="ghost" onClick={() => copy(c.message_draft, push, 'Message')}>Copy message</Button>}
            {c.email_draft && <Button size="xs" variant="ghost" onClick={() => copy(c.email_draft, push, 'Email draft')}>Copy email draft</Button>}
            {canDraft && (c.status === 'connected' || followDue) && <Button size="xs" variant="ghost" onClick={() => onDraft(c, c.status === 'connected' ? 'after_acceptance' : 'follow_up')} title="Draft the text for you to send">Draft message</Button>}
            {(c.status === 'requested' || c.status === 'messaged') && <Button size="xs" variant="ghost" onClick={() => onStatus(c, 'skip')} title="They never answered: take them off your list">No reply, drop</Button>}
            {c.project_ref && <Helper size="xs">Show: <Mono size="xs">{c.project_ref}</Mono></Helper>}
          </div>
        </div>
      )}
    </Card>
  )
}

const QUARANTINE = { suspect: ['Suspect', 'warn'], quarantined: ['Quarantined', 'bad'] }

function QuarantineRow({ q, onSet }) {
  const [confirm, setConfirm] = useState(false)
  const [label, tone] = QUARANTINE[q.state] || [q.state, 'neutral']
  const url = q.linkedin_url || (q.slug ? `https://www.linkedin.com/in/${q.slug}` : null)
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 14px', minWidth: 0, overflowWrap: 'anywhere' }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 220px', minWidth: 0 }}>
          {url ? <Link href={url} target="_blank" rel="noreferrer">{q.name || q.slug}</Link> : q.name}
          <Helper size="xs">{[q.headline, q.company].filter(Boolean).join(' · ')}</Helper>
        </div>
        <Tag tone={tone}>{label}</Tag>
        <Button size="xs" variant="primary" onClick={() => onSet(q, { state: 'cleared' })}>Clear</Button>
        {q.state !== 'quarantined' && (confirm
          ? <>
              <Button size="xs" variant="ghost" onClick={() => { setConfirm(false); onSet(q, { state: 'quarantined', reason: q.reason || 'Quarantined by me' }) }}>Yes, quarantine {q.name || q.slug}</Button>
              <Button size="xs" variant="ghost" onClick={() => setConfirm(false)}>Cancel</Button>
            </>
          : <Button size="xs" variant="ghost" onClick={() => setConfirm(true)} title="Skips their leads and posts; clearing later does not restore them">Quarantine</Button>)}
      </div>
      {q.reason && <Helper size="xs"><b>Reason:</b> {q.reason}</Helper>}
      {q.evidence && <Helper size="xs" style={{ whiteSpace: 'pre-wrap' }}><b>Evidence:</b> {q.evidence}</Helper>}
      {q.related_to && <Helper size="xs">{q.relation || 'related'}: {q.related_to}</Helper>}
    </Card>
  )
}

export default function People() {
  const navigate = useNavigate()
  const { toasts, push, dismiss } = useToasts()
  const [picked, setPicked] = useState(null)
  const [kind, setKind] = useState('')
  const [query, setQuery] = useState('')
  const [rows, setRows] = useState(null)
  const [err, setErr] = useState(null)
  const [usage, setUsage] = useState(null)
  const [invites, setInvites] = useState(null)
  const posts = useLoad('/hiring-posts', { limit: 200 }, 'Could not load posts')
  const quarantine = useLoad('/quarantine', null, 'Could not load the quarantine')
  const approvals = useApprovals(push)

  useEffect(() => {
    Promise.all(FETCH.map((status) => api.get('/contacts', { params: { status, limit: 500 } })))
      .then((res) => {
        setRows([...new Map(res.flatMap(({ data }) => data || []).map((c) => [c.id, c])).values()])
        setErr(null)
      })
      .catch((e) => setErr(e?.response?.data?.detail || 'Could not load people'))
    api.get('/linkedin/usage').then(({ data }) => setUsage(data)).catch(() => setUsage(null))
    api.get('/contacts/invites').then(({ data }) => setInvites(data)).catch(() => setInvites(null))
  }, [])

  const patchRow = (data) => setRows((rs) => rs.map((x) => (x.id === data.id ? { ...x, ...data } : x)))
  const setStatus = async (c, status) => {
    try {
      const { data } = await api.patch(`/contacts/${c.id}`, { status })
      if (data.invites) {
        // refresh the chip's numbers from the answer; "carried" only changes on a reload
        setInvites((cur) => ({ ...(cur || {}), ...data.invites }))
        if (data.invites.over_cap_by > 0) push({ kind: 'error', msg: `Recorded, but you are over the daily invite cap by ${data.invites.over_cap_by}` })
      }
      patchRow(data)
    } catch { push({ kind: 'error', msg: 'Could not update' }) }
  }
  const followUpSent = async (c) => {
    try {
      const { data } = await api.patch(`/contacts/${c.id}`, { follow_up_sent: true })
      patchRow(data)
    } catch (e) { push({ kind: 'error', msg: e?.response?.data?.detail || 'Could not record the follow-up' }) }
  }
  const draftMessage = async (c, stage) => {
    try {
      const { data } = await api.post(`/contacts/${c.id}/draft`, { stage })
      patchRow(data)
      push({ kind: 'success', msg: 'Draft ready: open Details' })
    } catch (e) { push({ kind: 'error', msg: e?.response?.data?.detail || 'Could not draft' }) }
  }

  const setPostStatus = async (p, status) => {
    try {
      const { data: row } = await api.patch(`/hiring-posts/${p.id}`, { status })
      posts.setData((d) => ({ ...d, posts: d.posts.map((x) => (x.id === p.id ? row : x)) }))
    } catch { push({ kind: 'error', msg: 'Could not update' }) }
  }
  const removePost = async (p) => {
    try {
      await api.delete(`/hiring-posts/${p.id}`)
      posts.setData((d) => ({ ...d, posts: d.posts.filter((x) => x.id !== p.id) }))
    } catch { push({ kind: 'error', msg: 'Could not delete' }) }
  }
  const setQuarantine = async (q, body) => {
    try {
      await api.patch(`/quarantine/${q.id}`, body)
      quarantine.reload()
      push({ kind: 'success', msg: body.state === 'cleared' ? 'Cleared' : 'Quarantined' })
    } catch (e) { push({ kind: 'error', msg: e?.response?.data?.detail || 'Could not update' }) }
  }

  const needle = query.trim().toLowerCase()
  const match = (...vals) => !needle || vals.some((v) => String(v || '').toLowerCase().includes(needle))
  const groups = useMemo(() => {
    const out = { new: [], invited: [], contacted: [], talking: [], closed: [] }
    const due = (c) => (c.follow_up?.due && !c.follow_up.closed) || c.send_today ? 0 : 1
    const list = (rows || []).filter((c) => !kind || c.lead_kind === kind || c.purpose === kind)
      .sort((a, b) => due(a) - due(b) || audienceRank(a) - audienceRank(b) || (b.score ?? -1) - (a.score ?? -1) || String(b.found_on || '').localeCompare(String(a.found_on || '')))
    // a referral given more than three weeks ago is a result, not a conversation
    const old = new Date(Date.now() - 21 * 86400000).toISOString()
    for (const c of list) out[c.status === 'referral' && String(c.last_action_at || '') < old ? 'closed' : GROUP[c.status] || 'new'].push(c)
    // someone already contacted: whoever moved last is on top
    const last = (c) => String(c.last_action_at || c.found_on || '')
    for (const k of ['invited', 'contacted', 'talking', 'closed']) out[k].sort((a, b) => last(b).localeCompare(last(a)))
    return out
  }, [rows, kind])
  const shown = Object.fromEntries(Object.entries(groups).map(([k, l]) => [k, l.filter((c) => match(c.name, c.company))]))
  const postRows = (posts.data?.posts || []).filter((x) => match(x.author_name, x.company))
    .sort((a, b) => (a.status === 'new' ? 0 : 1) - (b.status === 'new' ? 0 : 1) || String(b.added_at || '').localeCompare(String(a.added_at || '')))
  const held = listOf(quarantine.data, 'quarantine', 'profiles').filter((q) => q.state !== 'cleared' && match(q.name, q.company))
    .sort((a, b) => (a.state === 'suspect' ? 0 : 1) - (b.state === 'suspect' ? 0 : 1))

  const tab = picked || (groups.talking.length ? 'talking' : 'new')
  const n = (loaded, count) => (loaded == null ? null : count)
  const tabs = [
    ['new', 'To contact', n(rows, shown.new.length)],
    ['talking', 'Talking', n(rows, shown.talking.length)],
    ['contacted', 'Messaged', n(rows, shown.contacted.length)],
    ['invited', 'Invite pending', n(rows, shown.invited.length)],
    ['posts', 'Hiring posts', n(posts.data, postRows.filter((x) => x.status === 'new').length)],
    ['quarantine', 'Quarantine', n(quarantine.data, held.length)],
    ['closed', 'Closed', n(rows, shown.closed.length)],
    ['history', 'History'],
  ]
  const leads = shown[tab]

  return (
    <div style={{ position: 'relative', flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <HeaderRow as="header" variant="screen" align="flex-end" style={{ gap: 18, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 }}>
          <PageTitle>People</PageTitle>
          <Helper>People who can hire, refer or vouch for you. Muse finds and tracks them.</Helper>
        </div>
        <div style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
          <InviteChip inv={invites} />
          <SessionChip which="mock" s={usage?.mock} onRefresh={() => navigate('/settings#linkedin')} />
          <SessionChip which="main" s={usage?.main} onRefresh={() => navigate('/settings#linkedin')} />
        </div>
      </HeaderRow>
      <div className="v2-scroll" style={{ flex: 1, minHeight: 0, overflow: 'auto', padding: '12px clamp(12px, 4vw, 30px) 40px' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8, maxWidth: 1100 }}>
          <NeedsYou group="people" approvals={approvals} push={push} />
          <Tabs tabs={tabs} value={tab} onChange={setPicked} ariaLabel="Which people" />
          {tab !== 'history' && (
            <div style={{ display: 'flex', gap: 12, alignItems: 'center', flexWrap: 'wrap' }}>
              <SearchInput value={query} onChange={setQuery} placeholder="Search name or company" />
              {leads && <Select value={kind} options={[['', 'Every source'], ...Object.entries(KIND).map(([k, [l]]) => [k, l])]} onPick={setKind} width="170px" ariaLabel="Lead source" />}
            </div>
          )}
          {leads && <>
            <ListState data={rows} error={err} count={leads.length} empty={needle || kind ? 'No match.' : 'Nobody here yet.'} />
            {leads.map((c) => <LeadCard key={c.id} c={c} onStatus={setStatus} onFollowUp={followUpSent} onDraft={draftMessage} canDraft={invites?.drafts_enabled !== false} push={push} />)}
          </>}
          {tab === 'posts' && <>
            <ListState data={posts.data} error={posts.error} count={postRows.length} empty="No posts here yet." />
            {postRows.map((x) => <PostCard key={x.id} p={x} limits={posts.data?.limits} onStatus={setPostStatus} onDelete={removePost} push={push} />)}
          </>}
          {tab === 'quarantine' && <>
            <ListState data={quarantine.data} error={quarantine.error} count={held.length} empty="Nobody is flagged." />
            {held.map((q) => <QuarantineRow key={q.id} q={q} onSet={setQuarantine} />)}
          </>}
          {tab === 'history' && <History lane="people" />}
        </div>
      </div>
      <ToastStack toasts={toasts} onClose={dismiss} />
    </div>
  )
}
