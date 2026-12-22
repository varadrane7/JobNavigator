import React, { useState } from 'react'
import api from '../api'
import { useToasts, ToastStack } from '../Toast'
import { Button, Card, HeaderRow, Helper, Link, PageTitle, Tag } from '../ui'
import { useLoad, ListState, Tabs, History, NeedsYou, useApprovals, listOf, dayLabel } from '../outreach'
import { agoShort, tzDateKey } from '../time'
import '../theme.css'

// Emails: what Duet (the email agent) keeps track of, and what of it needs Varad. Threads come from
// /emails/threads (logged by the agent), sent mail from /emails/sent, open applications from /applications.

const CATEGORY = { interview: 'good', offer: 'good', recruiter: 'accent', rejection: 'bad' }
const FIRST = { needs_reply: 0, needs_varad: 0 }
const INBOX = new Set(['needs_reply', 'needs_varad', 'fyi'])
const OPEN_APPS = new Set(['applied', 'interview', 'offer'])

const inDays = (n) => tzDateKey(new Date(Date.now() + n * 86400000))
const dueTone = (day) => (day && day <= tzDateKey() ? 'warn' : 'neutral')

function ThreadRow({ t, onPatch }) {
  const company = t.company || t.job?.company
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 14px', minWidth: 0 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 220px', minWidth: 0, fontSize: 13, fontWeight: 600, overflowWrap: 'anywhere' }}>{t.subject || '(no subject)'}</div>
        {t.state === 'needs_varad' && <Tag tone="warn">needs you</Tag>}
        {t.state === 'needs_reply' && <Tag tone="accent">needs reply</Tag>}
        {t.category && t.category !== 'other' && <Tag tone={CATEGORY[t.category] || 'neutral'}>{t.category}</Tag>}
        {company && <Tag tone="neutral">{company}</Tag>}
        {t.due_on && <Tag tone={dueTone(t.due_on)}>due {t.due_on}</Tag>}
      </div>
      <Helper size="xs">{[t.from_name || t.from_email, t.last_at && `${agoShort(t.last_at)} ago`].filter(Boolean).join(' · ')}</Helper>
      {t.summary && <div style={{ fontSize: 'var(--t-12)', overflowWrap: 'anywhere' }}>{t.summary}</div>}
      {t.next_step && <Helper size="xs"><b>Next:</b> {t.next_step}</Helper>}
      <div style={{ display: 'flex', gap: 8 }}>
        <Button size="xs" variant="primary" onClick={() => onPatch(t, { state: 'done' }, 'Done')}>Done</Button>
        <Button size="xs" variant="ghost" title="Move to Waiting, due tomorrow" onClick={() => onPatch(t, { state: 'waiting', due_on: inDays(1) }, 'Snoozed until tomorrow')}>Snooze</Button>
      </div>
    </Card>
  )
}

function SentRow({ m, waiting }) {
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 2, padding: '6px 12px', minWidth: 0 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 220px', minWidth: 0, fontSize: 12.5, overflowWrap: 'anywhere' }}>{m.subject}</div>
        {m.answered ? <Tag tone="good">answered</Tag> : <Tag tone="neutral">no answer yet</Tag>}
        {waiting && m.follow_up_due && <Tag tone={dueTone(m.follow_up_due)}>follow up {m.follow_up_due}</Tag>}
      </div>
      <Helper size="xs">
        {[`to ${(m.to || []).join(', ')}`, m.sent_at && `${agoShort(m.sent_at)} ago`,
          m.company && `${m.company}${m.title ? ` · ${m.title}` : ''}`, m.lead && `lead: ${m.lead}`,
          m.follow_ups_sent ? `${m.follow_ups_sent} follow-up${m.follow_ups_sent === 1 ? '' : 's'} sent` : null,
          m.sent_copy === false && 'no copy in Sent folder'].filter(Boolean).join(' · ')}
      </Helper>
    </Card>
  )
}

function AppRow({ a }) {
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 2, padding: '8px 14px', minWidth: 0 }}>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        <div style={{ flex: '1 1 220px', minWidth: 0, fontSize: 13, overflowWrap: 'anywhere' }}>
          <b>{a.company}</b> · {a.url ? <Link href={a.url} target="_blank" rel="noreferrer">{a.title}</Link> : a.title}
        </div>
        <Tag tone={a.status === 'applied' ? 'neutral' : 'good'}>{a.status}</Tag>
        {a.next_action_date && <Tag tone={dueTone(a.next_action_date.slice(0, 10))}>due {a.next_action_date.slice(0, 10)}</Tag>}
      </div>
      {a.next_action && <Helper size="xs"><b>Next:</b> {a.next_action}</Helper>}
      {a.last_email_received && <Helper size="xs">Employer wrote {agoShort(a.last_email_received)} ago{a.last_email_snippet ? `: ${a.last_email_snippet}` : ''}</Helper>}
    </Card>
  )
}

export default function Emails() {
  const { toasts, push, dismiss } = useToasts()
  const [tab, setTab] = useState('inbox')
  const threads = useLoad('/emails/threads', null, 'Could not load the email threads')
  const sent = useLoad('/emails/sent', { days: 30 }, 'Could not load sent emails')
  const apps = useLoad('/applications', { limit: 2000 }, 'Could not load applications')
  const approvals = useApprovals(push, sent.reload)

  const patch = async (t, body, msg) => {
    try {
      await api.patch(`/emails/threads/${t.id}`, body)
      threads.setData((d) => listOf(d, 'threads').map((x) => (x.id === t.id ? { ...x, ...body } : x)))
      push({ kind: 'success', msg })
    } catch (e) { push({ kind: 'error', msg: e?.response?.data?.detail || 'Could not update the thread' }) }
  }

  const all = listOf(threads.data, 'threads')
  const inbox = all.filter((t) => INBOX.has(t.state))
    .sort((a, b) => (FIRST[a.state] ?? 1) - (FIRST[b.state] ?? 1) || String(b.last_at || '').localeCompare(String(a.last_at || '')))
  const waitingThreads = all.filter((t) => t.state === 'waiting')
    .sort((a, b) => String(a.due_on || '9999').localeCompare(String(b.due_on || '9999')))
  const sentRows = listOf(sent.data, 'sent', 'emails')
  // one row per open exchange: an email with no follow-up left is only in Sent
  const unanswered = sentRows.filter((m) => !m.answered && m.follow_up_due)
    .sort((a, b) => String(a.follow_up_due || '9999').localeCompare(String(b.follow_up_due || '9999')))
  const byDay = {}
  for (const m of sentRows) {
    const day = m.sent_at ? tzDateKey(new Date(m.sent_at)) : ''
    ;(byDay[day] ||= []).push(m)
  }
  // open applications with a next step due within a week, or an employer email in the last two
  const openApps = listOf(apps.data, 'applications').filter((a) => OPEN_APPS.has(a.status) && (
    (a.next_action_date && a.next_action_date.slice(0, 10) <= inDays(7))
    || (a.last_email_received && Date.now() - new Date(a.last_email_received).getTime() < 14 * 86400000)))
    .sort((a, b) => String(a.next_action_date || '9999').localeCompare(String(b.next_action_date || '9999')))

  const n = (load, count) => (load.data == null ? null : count)
  const tabs = [
    ['inbox', 'Inbox', n(threads, inbox.length)],
    ['waiting', 'Waiting', n(threads, waitingThreads.length + unanswered.length)],
    ['sent', 'Sent', n(sent, sentRows.length)],
    ['applications', 'Applications', n(apps, openApps.length)],
    ['history', 'History'],
  ]

  return (
    <div style={{ position: 'relative', flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <HeaderRow as="header" variant="screen" align="flex-end" style={{ gap: 18, flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 }}>
          <PageTitle>Emails</PageTitle>
          <Helper>Duet keeps track of your mail. Approve what goes out; nothing is sent until you tap Send.</Helper>
        </div>
      </HeaderRow>
      <div className="v2-scroll" style={{ flex: 1, minHeight: 0, overflow: 'auto', padding: '12px clamp(12px, 4vw, 30px) 40px' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 10, maxWidth: 1000 }}>
          <NeedsYou group="emails" approvals={approvals} push={push} />
          <Tabs tabs={tabs} value={tab} onChange={setTab} ariaLabel="Email lists" />
          {tab === 'inbox' && <>
            <ListState data={threads.data} error={threads.error} count={inbox.length} empty="Inbox is clear." />
            {inbox.map((t) => <ThreadRow key={t.id} t={t} onPatch={patch} />)}
          </>}
          {tab === 'waiting' && <>
            <ListState data={threads.data} error={threads.error || sent.error} count={waitingThreads.length + unanswered.length} empty="Nothing waiting on an answer." />
            {waitingThreads.map((t) => <ThreadRow key={t.id} t={t} onPatch={patch} />)}
            {unanswered.map((m) => <SentRow key={m.id} m={m} waiting />)}
          </>}
          {tab === 'sent' && <>
            <ListState data={sent.data} error={sent.error} count={sentRows.length} empty="No emails sent in the last 30 days." />
            {Object.keys(byDay).sort().reverse().map((day) => (
              <section key={day} style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                <Helper>{dayLabel(day)} · {byDay[day].length}</Helper>
                {byDay[day].map((m) => <SentRow key={m.id} m={m} />)}
              </section>
            ))}
          </>}
          {tab === 'applications' && <>
            <ListState data={apps.data} error={apps.error} count={openApps.length} empty="No application needs a step right now." />
            {openApps.map((a) => <AppRow key={a.id} a={a} />)}
          </>}
          {tab === 'history' && <History lane="email" />}
        </div>
      </div>
      <ToastStack toasts={toasts} onClose={dismiss} />
    </div>
  )
}
