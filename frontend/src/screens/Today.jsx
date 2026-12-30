import React, { useState, useEffect, useCallback } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'
import { useToasts, ToastStack } from '../Toast'
import { Button, Card, HeaderRow, Helper, Link, Mono, PageTitle, Tag, Heading, Notice, Spinner, scoreTone } from '../ui'
import { agoShort, tzDateKey, TZ_SHORT } from '../time'
import { useLoad, useApprovals, ApprovalList, ListState, listOf } from '../outreach'
import TailorPanel from './TailorPanel'
import '../theme.css'

// Today: the morning plan's fresh apply list (backend/curator/plan.py), everything waiting on Varad's
// approval (GET /approvals) and one line of what the agents did today. People are on People, mail on Emails.

// Today's fresh apply list with sponsor record and base résumé (also sent to Telegram at 9).
function ApplyList({ plan, onApplied, onSkip, onTailor, onMore }) {
  if (!plan) return null
  const { apply = [], target = 0, applied_today: done = 0 } = plan
  return (
    <section style={{ flex: '2 1 560px', minWidth: 0, display: 'flex', flexDirection: 'column', gap: 6 }}>
      <Heading strong={600} size={16}>Fresh to apply · {done}/{target} applied today</Heading>
      <Helper size="xs">Apply in this order: new, under 48 hours (then up to 7 days, tagged older), US, at or above the fit threshold, at most 3 per company; best fit first, then freshest.</Helper>
      {apply.length === 0 && (done >= target
        ? <Helper>Target done for today. <Link onClick={onMore}>Show 5 more</Link> if you want to keep going.</Helper>
        : <Helper>Nothing fresh above the threshold right now.</Helper>)}
      {apply.map((j, i) => (
        <Card key={j.id} style={{ display: 'flex', alignItems: 'center', gap: 10, padding: '8px 14px', minWidth: 0, flexWrap: 'wrap' }}>
          <Mono size="lg" style={{ flex: '0 0 24px', textAlign: 'right' }}>{i + 1}</Mono>
          <div style={{ minWidth: 0, flex: '1 1 200px', display: 'flex', flexDirection: 'column' }}>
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
    </section>
  )
}

// A new account's first steps (GET /setup-status, the same state as the connector's setup_status op).
// Only what the app cannot work without; the card is gone once those are done.
function SetupCard({ onOpen }) {
  const { data } = useLoad('/setup-status', null, '')
  const open = listOf(data).filter((i) => i.required && !i.done)
  if (!open.length) return null
  return (
    <Card style={{ width: '100%', display: 'flex', flexDirection: 'column', gap: 6, padding: '12px 14px' }}>
      <Heading strong={600} size={16}>Finish setup</Heading>
      {open.map((i) => (
        <Helper key={i.id}><Link onClick={() => onOpen(i.path)}>{i.label}</Link> · {i.next}</Helper>
      ))}
      <Helper size="xs">Your own AI agent can add searches, companies and your profile: <Link onClick={() => onOpen('/settings#advanced')}>connect it in Settings</Link>.</Helper>
    </Card>
  )
}

const APPROVAL_GROUPS = [['emails', 'Emails'], ['people', 'People'], ['other', 'Other']]

// The history's count names are matched loosely: any of these spellings adds up.
const SO_FAR = [
  ['invite', 'invites', ['invited', 'invite', 'invites', 'requested']],
  ['message', 'messages', ['messaged', 'message', 'messages', 'followed_up', 'followed up']],
  ['reply', 'replies', ['replied', 'reply', 'replies', 'referral']],
  ['email sent', 'emails sent', ['email_sent', 'emails_sent', 'sent']],
  ['reply in', 'replies in', ['email_received', 'emails_received', 'received', 'replies_in']],
]

function soFar(history) {
  const today = listOf(history, 'days').find((d) => d.date === tzDateKey())
  return SO_FAR.map(([one, many, names]) => {
    const n = names.reduce((sum, k) => sum + (today?.counts?.[k] || 0), 0)
    return `${n} ${n === 1 ? one : many}`
  }).join(' · ')
}

export default function Today() {
  const navigate = useNavigate()
  const { toasts, push, dismiss } = useToasts()
  const [plan, setPlan] = useState(null)
  const [planErr, setPlanErr] = useState(null)
  const [planMore, setPlanMore] = useState(0)
  const history = useLoad('/outreach/history', { days: 1 }, 'Could not load what happened today')
  const approvals = useApprovals(push, history.reload)

  const loadPlan = useCallback(() => {
    api.get('/plan/today', { params: { more: planMore } })
      .then(({ data }) => { setPlan(data); setPlanErr(null) })
      .catch((e) => { setPlan(null); setPlanErr(e?.response?.data?.detail || 'Could not load today\'s list') })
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
      approvals.reload()     // its apply ask closed with it
      setPlan((p) => (p ? { ...p, applied_today: (p.applied_today || 0) + 1 } : p))
      window.dispatchEvent(new CustomEvent('jn:counts-changed'))
      planUndo(j, `Applied to "${j.title}"`, { appId: res?.created_application_id || null, coId: res?.created_company_id || null })
    } catch { push({ kind: 'error', msg: `Couldn't update "${j.title}"` }) }
  }
  const skipPlanJob = async (j) => {
    try {
      await api.patch(`/jobs/${j.id}`, { status: 'skip', saved: false })
      dropFromPlan(j)
      approvals.reload()
      planUndo(j, `Skipped "${j.title}"`)
    } catch { push({ kind: 'error', msg: `Couldn't update "${j.title}"` }) }
  }

  const onAskJob = (a, action) => (action === 'applied' ? applyPlanJob : skipPlanJob)({ id: a.job_id, title: a.title })

  const waiting = APPROVAL_GROUPS.reduce((sum, [g]) => sum + approvals.groups[g].length, 0)
  const counts = [plan && `${(plan.apply || []).length} to apply`, approvals.data && `${waiting} waiting for your approval`].filter(Boolean).join(' · ')

  return (
    <div style={{ position: 'relative', flex: 1, minWidth: 0, display: 'flex', flexDirection: 'column', overflow: 'hidden' }}>
      <HeaderRow as="header" variant="screen" align="flex-end" style={{ gap: 18 }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 3, minWidth: 0 }}>
          <PageTitle>Today</PageTitle>
          <Helper>{[counts, TZ_SHORT].filter(Boolean).join(' · ')}</Helper>
        </div>
      </HeaderRow>

      <div className="v2-scroll" style={{ flex: 1, minHeight: 0, overflow: 'auto', padding: '16px clamp(12px, 4vw, 30px) 40px', display: 'flex', gap: 24, flexWrap: 'wrap', alignItems: 'flex-start', alignContent: 'flex-start' }}>
        <SetupCard onOpen={navigate} />
        {history.data && (
          <Helper size="xs" style={{ width: '100%' }}>
            Today so far: {soFar(history.data)} · <Link onClick={() => navigate('/people')}>People</Link> · <Link onClick={() => navigate('/emails')}>Emails</Link>
          </Helper>
        )}
        {history.error && <Helper size="xs" style={{ width: '100%' }}>{history.error}</Helper>}
        {planErr && <Notice tone="bad" style={{ width: '100%' }}>{planErr}</Notice>}
        {!plan && !planErr && <Spinner />}
        <ApplyList plan={plan} onApplied={applyPlanJob} onSkip={skipPlanJob} onTailor={setTailorJob} onMore={() => setPlanMore((m) => m + 5)} />
        <section style={{ flex: '1 1 340px', minWidth: 0, display: 'flex', flexDirection: 'column', gap: 6 }}>
          <Heading strong={600} size={16}>Needs your approval · {waiting}</Heading>
          <ListState data={approvals.data} error={approvals.error} count={waiting} empty="Nothing waiting on you." />
          {APPROVAL_GROUPS.filter(([g]) => approvals.groups[g].length).map(([g, label]) => (
            <div key={g} style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <Helper>{label} · {approvals.groups[g].length}</Helper>
              <ApprovalList rows={approvals.groups[g]} approvals={approvals} push={push} onJob={onAskJob} />
            </div>
          ))}
        </section>
      </div>
      {tailorJob && <TailorPanel job={tailorJob} onClose={() => setTailorJob(null)} pushToast={push} />}
      <ToastStack toasts={toasts} onClose={dismiss} />
    </div>
  )
}
