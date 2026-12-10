import React, { useState, useEffect, useCallback, useMemo } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'
import { useToasts, ToastStack } from '../Toast'
import { Button, Card, HeaderRow, Helper, Input, Label, Link, Mono, PageTitle, Select, Tag, Textarea, Heading, Notice, Spinner, scoreTone } from '../ui'
import { agoShort, tzDateKey, TZ_SHORT } from '../time'
import TailorPanel from './TailorPanel'
import '../theme.css'

// Today: the morning plan (backend/curator/plan.py: asks, the fresh apply list, Muse's outreach queue) and
// the people found today. The daily curator's ranked Top list was removed (the plan picks the jobs, Muse finds
// people); contacted / skipped people sink into a "Done" section at the bottom.

const KIND = { founder: 'Founder', hiring_manager: 'Hiring manager', recruiter: 'Recruiter', engineer: 'Engineer' }
// the lead pipeline's first steps; the rest (connected, messaged, replied, referral) live on People
const CONTACT_STATUS = [['new', 'New'], ['requested', 'Requested'], ['skip', 'Skip']]
const CONTACT_DONE = new Set(['requested', 'connected', 'messaged', 'replied', 'referral', 'snoozed', 'skip'])
// the lead scout's people (curator/scout.py) are worked on the People screen, not here
const SCOUTED = new Set(['hiring_post', 'project_fit', 'alumni', 'founder'])
const DIM = 0.55   // dims the card's text, never the card: opacity would trap the status dropdown under later cards
const copy = async (text, push, what) => {
  try { await navigator.clipboard.writeText(text); push({ kind: 'success', msg: `${what} copied` }) }
  catch { push({ kind: 'error', msg: 'Clipboard unavailable' }) }
}

function ContactCard({ c, job, onStatus, push }) {
  const done = CONTACT_DONE.has(c.status)
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 6, padding: '10px 14px' }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
        <div style={{ minWidth: 0, flex: 1, display: 'flex', flexDirection: 'column', opacity: done ? DIM : 1 }}>
          <Link href={c.linkedin_url} target="_blank" rel="noreferrer">{c.name}</Link>
          <Helper size="xs" style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{c.title || ''} · {c.company}{c.location ? ` · ${c.location}` : ''}</Helper>
          {job && <Helper size="xs" style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>re #{job.rank} {job.title}</Helper>}
        </div>
        {c.kind && <Tag style={{ opacity: done ? DIM : 1 }} tone={c.kind === 'hiring_manager' || c.kind === 'founder' ? 'accent' : 'neutral'}>{KIND[c.kind] || c.kind}</Tag>}
        <Select value={CONTACT_STATUS.some(([k]) => k === c.status) ? c.status : 'requested'} options={CONTACT_STATUS} onPick={(v) => onStatus(c, v)} width="120px" ariaLabel="Contact status" />
      </div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center', opacity: done ? DIM : 1 }}>
        {c.email
          ? <Helper size="xs" mono title="Guessed from the company's email format — verify before sending">{c.email} (guess)</Helper>
          : <Helper size="xs">No email found</Helper>}
        {c.email && <Button size="xs" variant="ghost" onClick={() => copy(c.email, push, 'Email')}>Copy email</Button>}
        {c.note && <Button size="xs" variant="ghost" onClick={() => copy(c.note, push, 'LinkedIn note')}>Copy note</Button>}
        {c.email_draft && <Button size="xs" variant="ghost" onClick={() => copy(c.email_draft, push, 'Email draft')}>Copy email draft</Button>}
        <Helper size="xs" style={{ marginLeft: 'auto' }}>via {String(c.source || '').replace('_', ' ')}</Helper>
      </div>
    </Card>
  )
}

const ASK_LABEL = { send_resume: 'Send résumé', send_email: 'Send email', reply_decision: 'Reply needs a decision', other: 'Ask', app_follow_up: 'Application follow-up', interview_prep: 'Interview prep', interview_docs: 'Interview prep prompt' }

// The morning plan (backend/curator/plan.py, also sent to Telegram at 9): open asks from Muse and the
// app, today's fresh apply list with sponsor record and base résumé, and the outreach waiting for Muse.
// A send_email ask's ready draft: To / Subject / body, and Send with a confirm step that names the recipient.
// A draft raised without a recipient, or with [FILL: ...] parts (interview thank-you / check-ins), is edited
// here first (PATCH /actions/{id}/draft); Send stays off until it has a To and no [FILL: left.
const splitAddrs = (t) => String(t || '').split(/[,;\s]+/).map((x) => x.trim()).filter(Boolean)

function DraftPreview({ a, onSend, onSaved }) {
  const [confirm, setConfirm] = useState(false)
  const [sending, setSending] = useState(false)
  const [edit, setEdit] = useState(null)       // {to, subject, body} while editing
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState(null)
  const d = a.draft
  const to = (d.to || []).join(', ')
  const needsFill = `${d.subject || ''}${d.body || ''}`.includes('[FILL:')
  const ready = !!to && !needsFill
  const send = async () => {
    setSending(true)
    try { await onSend(a) } finally { setSending(false); setConfirm(false) }
  }
  const save = async () => {
    setSaving(true); setErr(null)
    try {
      const { data } = await api.patch(`/actions/${a.id}/draft`, { to: splitAddrs(edit.to), subject: edit.subject, body: edit.body })
      onSaved(data); setEdit(null)
    } catch (e) { setErr(e?.response?.data?.detail || 'Could not save the draft') } finally { setSaving(false) }
  }
  if (edit) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
        <Input value={edit.to} onChange={(t) => setEdit((v) => ({ ...v, to: t }))} placeholder="To: name@company.com" ariaLabel="To" />
        <Input value={edit.subject} onChange={(t) => setEdit((v) => ({ ...v, subject: t }))} ariaLabel="Subject" />
        <Textarea value={edit.body} onChange={(t) => setEdit((v) => ({ ...v, body: t }))} rows={9} ariaLabel="Body" />
        {err && <Helper size="xs" style={{ color: 'var(--bad)' }}>{err}</Helper>}
        <div style={{ display: 'flex', gap: 8 }}>
          <Button size="xs" variant="primary" disabled={saving} onClick={save}>{saving ? 'Saving…' : 'Save draft'}</Button>
          <Button size="xs" variant="ghost" disabled={saving} onClick={() => setEdit(null)}>Cancel</Button>
        </div>
      </div>
    )
  }
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
      <Helper size="xs">To: {to || <b>nobody yet</b>}{d.cc?.length ? ` · cc ${d.cc.join(', ')}` : ''}{d.attachments?.length ? ` · ${d.attachments.length} résumé PDF` : ''}</Helper>
      <Helper size="xs">Subject: {d.subject}</Helper>
      <div style={{ fontSize: 12, whiteSpace: 'pre-wrap', maxHeight: 140, overflow: 'auto', padding: '4px 8px', border: '1px solid var(--border, #ddd)', borderRadius: 4 }}>{d.body}</div>
      {confirm
        ? <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            <Helper size="xs">Send to {to}?</Helper>
            <Button size="xs" variant="primary" disabled={sending} onClick={send}>{sending ? 'Sending…' : 'Yes, send'}</Button>
            <Button size="xs" variant="ghost" disabled={sending} onClick={() => setConfirm(false)}>Cancel</Button>
          </div>
        : <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
            <Button size="xs" variant="ai" disabled={!ready} onClick={() => setConfirm(true)}
              title={ready ? 'Send this email' : (to ? 'Fill in the [FILL: …] parts first' : 'Add the To address first')}>Send</Button>
            <Button size="xs" variant="ghost" onClick={() => setEdit({ to, subject: d.subject || '', body: d.body || '' })}>Edit</Button>
            {!ready && <Helper size="xs">{to ? 'Fill in the [FILL: …] parts, then send.' : 'Add the To address, then send.'}</Helper>}
          </div>}
    </div>
  )
}

// Emails sent from the app today (resolved send_email asks; GET /plan/today `sent`); older ones are in the mail Sent folder.
function SentList({ sent = [] }) {
  if (!sent.length) return null
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4, marginTop: 10 }}>
      <Heading strong={600} size={16}>Sent today · {sent.length}</Heading>
      {sent.map((m) => (
        <Card key={m.id} style={{ display: 'flex', flexDirection: 'column', gap: 2, padding: '6px 12px' }}>
          <div style={{ fontSize: 12.5, whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }} title={m.subject}>{m.subject}</div>
          <Helper size="xs">
            {[`to ${(m.to || []).join(', ')}`, m.sent_at && `${agoShort(m.sent_at)} ago`,
              m.company && `${m.company}${m.title ? ` · ${m.title}` : ''}`, m.lead && `lead: ${m.lead}`,
              m.sent_copy === false && 'no copy in Sent folder'].filter(Boolean).join(' · ')}
          </Helper>
        </Card>
      ))}
    </div>
  )
}

function MorningPlan({ plan, onResolve, onSend, onDraftSaved, onApplied, onSkip, onTailor, onMore, onCopy }) {
  if (!plan) return null
  const { apply = [], asks = [], outreach = [], sent = [], target = 0, applied_today: done = 0 } = plan
  return (
    <section style={{ width: '100%', display: 'flex', gap: 24, flexWrap: 'wrap', alignItems: 'flex-start' }}>
      <div style={{ flex: '2 1 560px', minWidth: 0, display: 'flex', flexDirection: 'column', gap: 6 }}>
        <Heading strong={600} size={16}>Fresh to apply · {done}/{target} applied today</Heading>
        <Helper size="xs">Apply in this order: new, under 48 hours (then up to 7 days, tagged older), US, at or above the fit threshold, at most 3 per company; best fit first, then freshest.</Helper>
        {apply.length === 0 && (done >= target
          ? <Helper>Target done for today. <Link onClick={onMore}>Show 5 more</Link> if you want to keep going.</Helper>
          : <Helper>Nothing fresh above the threshold right now.</Helper>)}
        {apply.map((j, i) => (
          <Card key={j.id} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 14px', minWidth: 0 }}>
            <Mono size="lg" style={{ flex: '0 0 24px', textAlign: 'right' }}>{i + 1}</Mono>
            <div style={{ minWidth: 0, flex: 1, display: 'flex', flexDirection: 'column' }}>
              <Link href={j.url} target="_blank" rel="noreferrer" style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>{j.title}</Link>
              <Helper size="xs" style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                {j.company}{j.posted_at ? ` · ${agoShort(j.posted_at)} ago` : ''} · {j.lane} → {j.base_resume || `no ${j.lane} base yet`}
              </Helper>
            </div>
            {j.older && <Tag tone="neutral" title="Posted 2-7 days ago: filling the list when too few fresh jobs are left">older</Tag>}
            {j.score != null && <Tag tone={scoreTone(j.score)} title="Best résumé fit">{Math.round(j.score)}</Tag>}
            <Tag tone={j.h1b_verdict === 'likely' ? 'good' : j.h1b_verdict === 'unlikely' ? 'warn' : 'neutral'} title="Sponsor record (H-1B data)">{j.sponsor}</Tag>
            <Button size="xs" variant="ai" onClick={() => onTailor(j)} title="Pick-only tailoring from the point bank">Tailor</Button>
            <Button size="xs" variant="primary" onClick={() => onApplied(j)}>Applied</Button>
            <Button size="xs" variant="ghost" onClick={() => onSkip(j)}>Skip</Button>
          </Card>
        ))}
      </div>
      <div style={{ flex: '1 1 340px', minWidth: 0, display: 'flex', flexDirection: 'column', gap: 6 }}>
        <Heading strong={600} size={16}>Asks for you · {asks.length}</Heading>
        {asks.length === 0 && <Helper>Nothing waiting on you.</Helper>}
        {asks.map((a) => (
          <Card key={a.id} style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 14px' }}>
            <Label size="xs">{ASK_LABEL[a.kind] || a.kind}{a.agent ? ` · from ${a.agent}` : ''}</Label>
            <div style={{ fontSize: 13 }}>{a.text}</div>
            {(a.lead || a.resume || a.attachments) && (
              <Helper size="xs">{[a.lead && `to ${a.lead}`, a.resume && `résumé: ${a.resume}`, a.attachments && `attach: ${a.attachments.join(', ')}`].filter(Boolean).join(' · ')}</Helper>
            )}
            {a.kind === 'send_email' && a.draft && <DraftPreview a={a} onSend={onSend} onSaved={onDraftSaved} />}
            <div style={{ display: 'flex', gap: 8, alignItems: 'center' }}>
              {(a.link || a.job_url) && <Link href={a.link || a.job_url} target="_blank" rel="noreferrer">Open</Link>}
              {a.prompt && <Button size="xs" variant="ai" title="Paste into Claude desktop (JobNavigator MCP) to build the interview docs" onClick={() => onCopy(a.prompt, 'Prompt')}>Copy prompt</Button>}
              <Button size="xs" variant="primary" style={{ marginLeft: 'auto' }} onClick={() => onResolve(a, 'done')}>Done</Button>
              <Button size="xs" variant="ghost" onClick={() => onResolve(a, 'snooze')}>Snooze 1 day</Button>
            </div>
          </Card>
        ))}
        <Helper size="xs" style={{ marginTop: 6 }}>
          {outreach.length ? `Muse outreach waiting: ${outreach.length} (${[...new Set(outreach.map((o) => o.company).filter(Boolean))].slice(0, 6).join(', ')})` : 'No outreach waiting for Muse.'}
        </Helper>
        <SentList sent={sent} />
      </div>
    </section>
  )
}

export default function Today() {
  const navigate = useNavigate()
  const { toasts, push, dismiss } = useToasts()
  const day = tzDateKey()
  const [data, setData] = useState(null)
  const [err, setErr] = useState(null)
  const [due, setDue] = useState(null)
  const [plan, setPlan] = useState(null)
  const [planMore, setPlanMore] = useState(0)

  const loadPlan = useCallback(() => {
    api.get('/plan/today', { params: { more: planMore } }).then(({ data }) => setPlan(data)).catch(() => setPlan(null))
  }, [planMore])
  useEffect(() => { loadPlan() }, [loadPlan])
  const [tailorJob, setTailorJob] = useState(null)
  // Applied / Skip on the fresh list: the same PATCH as the Feed (Applied creates the Application, which queues
  // Muse's outreach task), the job leaves the list, and Undo puts it back like the Feed's Undo does.
  const dropFromPlan = (j) => setPlan((p) => (p ? { ...p, apply: p.apply.filter((x) => x.id !== j.id) } : p))
  const planUndo = (j, msg, created) => push({ kind: 'undo', msg, action: 'Undo', onAction: async () => {
    try {
      if (created?.appId) await api.delete(`/applications/${created.appId}`)
      if (created?.coId) await api.delete(`/companies/${created.coId}`)
      await api.patch(`/jobs/${j.id}`, { status: 'new', saved: false })
      loadPlan()
      window.dispatchEvent(new CustomEvent('jn:counts-changed'))
    } catch { push({ kind: 'error', msg: `Couldn't undo that — "${j.title}" is unchanged` }); loadPlan() }
  } })
  const applyPlanJob = async (j) => {
    try {
      const { data: res } = await api.patch(`/jobs/${j.id}`, { status: 'applied' })
      dropFromPlan(j)
      setPlan((p) => (p ? { ...p, applied_today: (p.applied_today || 0) + 1 } : p))
      window.dispatchEvent(new CustomEvent('jn:counts-changed'))
      planUndo(j, `Applied to "${j.title}"`, { appId: res?.created_application_id || null, coId: res?.created_company_id || null })
    } catch { push({ kind: 'error', msg: `Couldn't update "${j.title}"` }) }
  }
  const skipPlanJob = async (j) => {
    try {
      await api.patch(`/jobs/${j.id}`, { status: 'skip', saved: false })
      dropFromPlan(j)
      planUndo(j, `Skipped "${j.title}"`)
    } catch { push({ kind: 'error', msg: `Couldn't update "${j.title}"` }) }
  }
  const resolveAsk = async (a, action) => {
    try {
      await api.post(`/actions/${a.id}/resolve`, { action, days: 1 })
      setPlan((p) => ({ ...p, asks: p.asks.filter((x) => x.id !== a.id) }))
      push({ kind: 'success', msg: action === 'done' ? 'Done' : 'Snoozed until tomorrow' })
    } catch { push({ kind: 'error', msg: 'Could not update the ask' }) }
  }

  const draftSaved = (row) => setPlan((p) => ({ ...p, asks: p.asks.map((x) => (x.id === row.id ? { ...x, ...row } : x)) }))
  const sendAsk = async (a) => {
    try {
      const { data } = await api.post(`/actions/${a.id}/send`)
      setPlan((p) => ({ ...p, asks: p.asks.filter((x) => x.id !== a.id) }))
      push({ kind: 'success', msg: `Sent to ${(data.to || []).join(', ')}${data.sent_copy && !data.sent_copy.saved ? ' (no copy in the Sent folder)' : ''}` })
      loadPlan()
    } catch (e) { push({ kind: 'error', msg: e?.response?.data?.detail || 'The email was not sent' }) }
  }

  useEffect(() => {
    api.get('/contacts', { params: { due: true, limit: 200 } }).then(({ data }) => setDue((data || []).length)).catch(() => setDue(null))
  }, [])

  const load = useCallback(() => {
    api.get('/curator/today', { params: { day } })
      .then(({ data }) => { setData(data); setErr(null) })
      .catch((e) => setErr(e?.response?.data?.detail || 'Could not load today\'s list'))
  }, [day])
  useEffect(() => { load() }, [load])

  const setContactStatus = async (c, status) => {
    try {
      await api.patch(`/contacts/${c.id}`, { status })
      setData((d) => ({ ...d, contacts: d.contacts.map((x) => (x.id === c.id ? { ...x, status } : x)) }))
    } catch { push({ kind: 'error', msg: 'Could not update the contact' }) }
  }

  const allJobs = data?.jobs || []
  const allContacts = useMemo(() => (data?.contacts || []).filter((c) => !SCOUTED.has(c.lead_kind)), [data])
  const jobContacts = useMemo(() => allContacts.filter((c) => c.purpose !== 'network'), [allContacts])
  const network = useMemo(() => allContacts.filter((c) => c.purpose === 'network' && !CONTACT_DONE.has(c.status)), [allContacts])
  // a lead found for an older Top pick still names its job (the jobs of past days' lists)
  const jobById = useMemo(() => Object.fromEntries(allJobs.map((j) => [j.id, j])), [allJobs])
  const contacts = useMemo(() => jobContacts.filter((c) => !CONTACT_DONE.has(c.status)), [jobContacts])
  const doneContacts = useMemo(() => allContacts.filter((c) => CONTACT_DONE.has(c.status)), [allContacts])

  return (
    <div style={{ position: 'relative', flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <HeaderRow as="header" variant="screen" align="flex-end" style={{ gap: 18 }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 }}>
          <PageTitle>Today</PageTitle>
          <Helper>{`Fresh jobs to apply to, asks for you and Muse's outreach · ${TZ_SHORT}`}</Helper>
        </div>
        <div style={{ marginLeft: 'auto', display: 'flex', alignItems: 'center', gap: 10 }}>
          {due ? <Button variant="ghost" onClick={() => navigate('/people')} title="People whose next step is due">{due} network action{due === 1 ? '' : 's'} due</Button> : null}
        </div>
      </HeaderRow>

      <div className="v2-scroll" style={{ flex: 1, minHeight: 0, overflow: 'auto', padding: '16px 30px 40px', display: 'flex', gap: 24, flexWrap: 'wrap', alignItems: 'flex-start' }}>
        {err && <Notice tone="bad" style={{ width: '100%' }}>{err}</Notice>}
        <MorningPlan plan={plan} onResolve={resolveAsk} onSend={sendAsk} onDraftSaved={draftSaved} onApplied={applyPlanJob} onSkip={skipPlanJob} onTailor={setTailorJob} onMore={() => setPlanMore((m) => m + 5)} onCopy={(text, what) => copy(text, push, what)} />
        {!data && !err && <Spinner />}
        {data && (
          <>
            {allContacts.length > 0 && <section style={{ flex: '1 1 340px', minWidth: 0, display: 'flex', flexDirection: 'column', gap: 8 }}>
              <Heading strong={600} size={16}>People to contact</Heading>
              {jobContacts.length === 0 && <Helper>Nobody found for {day} yet.</Helper>}
              {contacts.map((c) => <ContactCard key={c.id} c={c} job={jobById[c.job_id]} onStatus={setContactStatus} push={push} />)}
              {network.length > 0 && (
                <>
                  <Heading strong={600} size={16} style={{ marginTop: 14 }}>People to know</Heading>
                  <Helper size="xs">Engineering leaders at good companies, open role or not. Ask for a chat, and a referral when a role opens.</Helper>
                  {network.map((c) => <ContactCard key={c.id} c={c} onStatus={setContactStatus} push={push} />)}
                </>
              )}
              {doneContacts.length > 0 && (
                <>
                  <Heading strong={600} size={16} style={{ marginTop: 14 }}>Requested / skipped · {doneContacts.length}</Heading>
                  {doneContacts.map((c) => <ContactCard key={c.id} c={c} job={jobById[c.job_id]} onStatus={setContactStatus} push={push} />)}
                </>
              )}
            </section>}
          </>
        )}
      </div>
      {tailorJob && <TailorPanel job={tailorJob} onClose={() => setTailorJob(null)} pushToast={push} />}
      <ToastStack toasts={toasts} onClose={dismiss} />
    </div>
  )
}
