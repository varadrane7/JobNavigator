import React, { useState, useEffect, useCallback, useRef } from 'react'
import api from './api'
import ApprovalCard from './ApprovalCard'
import { Card, Chip, Helper, Heading, Link, Notice, Spinner } from './ui'
import { APP_TZ, tzDateKey } from './time'

// Shared by Today, People and Emails: what is waiting on Varad (GET /approvals), the tab chips,
// the loading / error states and the day-by-day outreach history.

export const copyText = async (text, push, what) => {
  try { await navigator.clipboard.writeText(text); push({ kind: 'success', msg: `${what} copied` }) }
  catch { push({ kind: 'error', msg: 'Clipboard unavailable' }) }
}

// An endpoint may answer with a bare list or wrap it in an object; either is read.
export const listOf = (d, ...keys) => {
  if (Array.isArray(d)) return d
  for (const k of [...keys, 'items', 'rows']) if (Array.isArray(d?.[k])) return d[k]
  return []
}

export const dayLabel = (key) => {
  if (!key) return 'No date'
  if (key === tzDateKey()) return 'Today'
  const d = new Date(`${key}T12:00:00Z`)
  return Number.isNaN(d.getTime()) ? key : d.toLocaleDateString('en-US', { weekday: 'short', month: 'short', day: 'numeric', timeZone: 'UTC' })
}

// One GET: data is null until it answers, error is the server's detail or `fail`.
export function useLoad(url, params, fail) {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const key = JSON.stringify(params || null)
  const reload = useCallback(() => {
    const p = JSON.parse(key)
    api.get(url, p ? { params: p } : undefined)
      .then(({ data: d }) => { setData(d); setError(null) })
      .catch((e) => setError(e?.response?.data?.detail || fail))
  }, [url, key, fail])
  useEffect(() => { reload() }, [reload])
  return { data, setData, error, reload }
}

export function ListState({ data, error, count, empty }) {
  if (error) return <Notice tone="bad">{error}</Notice>
  if (data == null) return <Spinner />
  return count === 0 ? <Helper>{empty}</Helper> : null
}

export function Tabs({ tabs, value, onChange, ariaLabel }) {
  return (
    <div role="group" aria-label={ariaLabel} style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
      {tabs.map(([k, label, n]) => (
        <Chip key={k} on={k === value} onClick={() => onChange(k)}>{n == null ? label : `${label} · ${n}`}</Chip>
      ))}
    </div>
  )
}

const GROUPS = ['emails', 'people', 'other']
const POLL_MS = 15000   // while a résumé is being made, so Send wakes up by itself

export function useApprovals(push, onChanged) {
  const { data, setData, error, reload } = useLoad('/approvals', null, 'Could not load your approvals')
  const changed = useRef(onChanged)
  changed.current = onChanged
  const groups = Object.fromEntries(GROUPS.map((g) => [g, data?.[g] || []]))
  const making = GROUPS.some((g) => groups[g].some((a) => a.resume?.state === 'making'))
  useEffect(() => {
    if (!making) return undefined
    const t = setTimeout(reload, POLL_MS)
    return () => clearTimeout(t)
  }, [making, data, reload])

  const edit = (fn) => setData((d) => (d ? { ...d, ...Object.fromEntries(GROUPS.map((g) => [g, fn(d[g] || [])])) } : d))
  const drop = (id) => edit((rows) => rows.filter((x) => x.id !== id))

  const resolve = async (a, action) => {
    try {
      await api.post(`/actions/${a.id}/resolve`, { action, days: 1 })
      drop(a.id)
      push({ kind: 'success', msg: action === 'done' ? 'Done' : 'Snoozed until tomorrow' })
      changed.current?.()
    } catch { push({ kind: 'error', msg: 'Could not update the ask' }) }
  }
  const send = async (a) => {
    try {
      const { data: res } = await api.post(`/actions/${a.id}/send`)
      drop(a.id)
      push({ kind: 'success', msg: `Sent to ${(res.to || []).join(', ')}${res.sent_copy && !res.sent_copy.saved ? ' (no copy in the Sent folder)' : ''}` })
      changed.current?.()
    } catch (e) { push({ kind: 'error', msg: e?.response?.data?.detail || 'The email was not sent' }) }
  }
  // the PATCH answers with a plain ask row: keep the post and résumé objects until the reload brings new ones
  const saved = (row) => {
    edit((rows) => rows.map((x) => (x.id === row.id ? { ...x, ...row, resume: x.resume, post: x.post } : x)))
    reload()
  }
  return { data, error, reload, groups, resolve, send, saved }
}

export function ApprovalList({ rows, approvals, push, onJob }) {
  return rows.map((a) => (
    <ApprovalCard key={a.id} a={a} onSend={approvals.send} onResolve={approvals.resolve} onSaved={approvals.saved} onJob={onJob}
      onCopy={(text, what) => copyText(text, push, what)} />
  ))
}

export function NeedsYou({ group, approvals, push }) {
  const rows = approvals.groups[group]
  return (
    <section style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      <Heading strong={600} size={16}>Needs you · {rows.length}</Heading>
      <ListState data={approvals.data} error={approvals.error} count={rows.length} empty="Nothing waiting on you." />
      <ApprovalList rows={rows} approvals={approvals} push={push} />
    </section>
  )
}

const timeOf = (iso) => {
  const d = new Date(iso)
  return iso && !Number.isNaN(d.getTime()) ? d.toLocaleTimeString('en-US', { hour: 'numeric', minute: '2-digit', timeZone: APP_TZ }) : ''
}

export function History({ lane }) {
  const { data, error } = useLoad('/outreach/history', { days: 14, lane }, 'Could not load the history')
  const days = listOf(data, 'days')
  return (
    <>
      <ListState data={data} error={error} count={days.length} empty="Nothing recorded in the last 14 days." />
      {days.map((d) => (
        <Card key={d.date} style={{ display: 'flex', flexDirection: 'column', gap: 4, padding: '8px 14px' }}>
          <Heading strong={600} size={14}>{dayLabel(d.date)}</Heading>
          <Helper size="xs">{Object.entries(d.counts || {}).filter(([, n]) => n).map(([k, n]) => `${k.replace(/_/g, ' ')} ${n}`).join(' · ')}</Helper>
          {(d.events || []).map((e, i) => (
            <div key={i} style={{ display: 'flex', gap: 8, alignItems: 'baseline', flexWrap: 'wrap', fontSize: 'var(--t-12)' }}>
              <Helper size="xs" mono>{timeOf(e.at)}</Helper>
              <span style={{ flex: '1 1 180px', minWidth: 0, overflowWrap: 'anywhere' }}>{e.text || e.what}</span>
              {e.agent && <Helper size="xs">{e.agent}</Helper>}
              {e.link && <Link href={e.link} target="_blank" rel="noreferrer">Open</Link>}
            </div>
          ))}
        </Card>
      ))}
    </>
  )
}
