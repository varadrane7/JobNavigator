import React, { useState } from 'react'
import api from './api'
import { Button, Card, Helper, Input, Label, Link, Tag, Textarea } from './ui'

// One thing waiting on Varad, the same card on Today, People and Emails: who, why, which résumé will be
// linked, what it is about, and for a send_email ask the draft with Send behind a confirm that names the
// recipient. Nothing is sent without that second tap.

export const ASK_LABEL = { send_resume: 'Send résumé', send_email: 'Send email', reply_decision: 'Reply needs a decision', apply: 'Apply now', other: 'Ask', app_follow_up: 'Application follow-up', interview_prep: 'Interview prep', interview_docs: 'Interview prep prompt' }

const splitAddrs = (t) => String(t || '').split(/[,;\s]+/).map((x) => x.trim()).filter(Boolean)

// A draft raised without a recipient, or with [FILL: ...] parts (interview thank-you / check-ins), is edited
// here first (PATCH /actions/{id}/draft); Send stays off until it has a To and no [FILL: left.
function DraftPreview({ a, making, onSend, onSaved }) {
  const [confirm, setConfirm] = useState(false)
  const [sending, setSending] = useState(false)
  const [edit, setEdit] = useState(null)       // {to, subject, body} while editing
  const [saving, setSaving] = useState(false)
  const [err, setErr] = useState(null)
  const d = a.draft
  const to = (d.to || []).join(', ')
  const needsFill = `${d.subject || ''}${d.body || ''}`.includes('[FILL:')
  const ready = !!to && !needsFill && !making
  const blocked = !to ? 'Add the To address first' : needsFill ? 'Fill in the [FILL: …] parts first' : 'The résumé is still being made'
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
    <div style={{ display: 'flex', flexDirection: 'column', gap: 4, minWidth: 0 }}>
      <Helper size="xs">To: {to || <b>nobody yet</b>}{d.cc?.length ? ` · cc ${d.cc.join(', ')}` : ''}{d.attachments?.length ? ` · ${d.attachments.length} résumé PDF` : ''}</Helper>
      <Helper size="xs">Subject: {d.subject}</Helper>
      <div style={{ fontSize: 12, whiteSpace: 'pre-wrap', overflowWrap: 'anywhere', maxHeight: 140, overflow: 'auto', padding: '4px 8px', border: '1px solid var(--border, #ddd)', borderRadius: 'var(--radius-inline)' }}>{d.body}</div>
      {confirm
        ? <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <Helper size="xs">Send to {to}?</Helper>
            <Button size="xs" variant="primary" disabled={sending || !ready} onClick={send}>{sending ? 'Sending…' : 'Yes, send'}</Button>
            <Button size="xs" variant="ghost" disabled={sending} onClick={() => setConfirm(false)}>Cancel</Button>
          </div>
        : <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <Button size="xs" variant="ai" disabled={!ready} onClick={() => setConfirm(true)} title={ready ? 'Send this email' : blocked}>Send</Button>
            <Button size="xs" variant="ghost" onClick={() => setEdit({ to, subject: d.subject || '', body: d.body || '' })}>Edit</Button>
            {!ready && <Helper size="xs">{blocked}.</Helper>}
          </div>}
    </div>
  )
}

const RESUME_STATE = { ready: ['ready', 'good'], making: ['still being made', 'warn'], failed: ['failed: base used', 'bad'] }

// the approvals rows carry {id, name, state, url}; a plain ask row only the résumé's name
function ResumeLine({ resume }) {
  if (!resume || resume.state === 'none') return null
  if (typeof resume === 'string') return <Helper size="xs">Résumé: {resume}</Helper>
  const state = RESUME_STATE[resume.state]
  return (
    <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
      <Helper size="xs">Résumé: {resume.name || 'base résumé'}</Helper>
      {state && <Tag tone={state[1]}>{state[0]}</Tag>}
      {resume.url && <Link href={resume.url} target="_blank" rel="noreferrer">View résumé</Link>}
    </div>
  )
}

const replySubject = (a) => a.thread?.subject || a.thread_subject
  || (a.draft?.in_reply_to || /^re:/i.test(a.draft?.subject || '') ? String(a.draft.subject || '').replace(/^(re:\s*)+/i, '') : null)

export default function ApprovalCard({ a, onSend, onResolve, onSaved, onCopy, onJob }) {
  const who = a.lead || a.post?.author || (a.draft?.to || []).join(', ')
  const job = [a.title, a.company].filter(Boolean).join(' · ')
  const jobUrl = a.job_url
  const apply = a.kind === 'apply' && a.job_id && onJob     // Applied / Skip change the job, which closes the ask
  const link = apply ? jobUrl || a.link : a.link || (job ? null : jobUrl)
  const thread = replySubject(a)
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 14px', minWidth: 0 }}>
      <Label size="xs">{ASK_LABEL[a.kind] || a.kind}{a.agent ? ` · from ${a.agent}` : ''}</Label>
      {who && <div style={{ fontSize: 13, fontWeight: 600, overflowWrap: 'anywhere' }}>{who}</div>}
      <div style={{ fontSize: 13, overflowWrap: 'anywhere' }}>{a.why || a.text}</div>
      {thread && <Helper size="xs">Reply in thread: {thread}</Helper>}
      {job && <Helper size="xs">Job: {jobUrl ? <Link href={jobUrl} target="_blank" rel="noreferrer">{job}</Link> : job}</Helper>}
      {a.post?.url && <Helper size="xs">Post: <Link href={a.post.url} target="_blank" rel="noreferrer">{a.post.author ? `${a.post.author}’s hiring post` : 'hiring post'}</Link></Helper>}
      <ResumeLine resume={a.resume} />
      {a.attachments && <Helper size="xs">Attach: {a.attachments.join(', ')}</Helper>}
      {a.kind === 'send_email' && a.draft && <DraftPreview a={a} making={a.resume?.state === 'making'} onSend={onSend} onSaved={onSaved} />}
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        {link && <Link href={link} target="_blank" rel="noreferrer">{apply ? 'Open posting' : 'Open'}</Link>}
        {a.prompt && <Button size="xs" variant="ai" title="Paste into Claude desktop (JobNavigator MCP) to build the interview docs" onClick={() => onCopy(a.prompt, 'Prompt')}>Copy prompt</Button>}
        <Button size="xs" variant="primary" style={{ marginLeft: 'auto' }} onClick={() => (apply ? onJob(a, 'applied') : onResolve(a, 'done'))}>{apply ? 'Applied' : 'Done'}</Button>
        {apply && <Button size="xs" variant="ghost" onClick={() => onJob(a, 'skip')}>Skip</Button>}
        <Button size="xs" variant="ghost" onClick={() => onResolve(a, 'snooze')}>Snooze 1 day</Button>
      </div>
    </Card>
  )
}
