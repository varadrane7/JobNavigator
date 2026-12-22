import React, { useState } from 'react'
import { Button, Card, Helper, Link, Mono, Select, Tag } from './ui'
import { agoShort } from './time'
import { copyText as copy } from './outreach'

// A LinkedIn "we're hiring" post an agent sent in (POST /api/hiring-posts, or add_hiring_post over the
// connector; docs/HIRING_POSTS.md), with its text and the agent's summary. The target is a post under a
// day old with under 100 likes; posts outside that are kept and flagged, never hidden.

const STATUS = [['new', 'New'], ['emailed', 'Emailed'], ['skipped', 'Skipped']]
const CLIP = 360

export function ageTag(p, maxHours = 24) {
  const age = p.checks?.age_hours
  if (age == null) return ['Age unknown', 'neutral', 'The agent did not send when the post went up']
  const label = `${agoShort(p.posted_at)} old`
  return age < maxHours ? [label, 'good', 'Under a day old'] : [label, 'warn', `Older than ${maxHours} hours`]
}

export function likesTag(p, maxLikes = 100) {
  if (p.likes == null) return null
  const label = `${p.likes} like${p.likes === 1 ? '' : 's'}`
  return p.likes < maxLikes ? [label, 'good', `Under ${maxLikes} likes`] : [label, 'warn', `${maxLikes} likes or more: crowded already`]
}

export function PostCard({ p, limits, onStatus, onDelete, push }) {
  const [open, setOpen] = useState(false)
  const long = (p.text || '').length > CLIP
  const shown = open || !long ? p.text : `${p.text.slice(0, CLIP).trimEnd()}…`
  const [ageLabel, ageTone, ageWhy] = ageTag(p, limits?.max_age_hours)
  const likes = likesTag(p, limits?.max_likes)
  const done = p.status !== 'new'
  return (
    <Card style={{ display: 'flex', flexDirection: 'column', gap: 8, padding: '12px 14px', opacity: done ? 0.65 : 1 }}>
      <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0, flexWrap: 'wrap' }}>
        <div style={{ minWidth: 0, flex: '1 1 240px', display: 'flex', flexDirection: 'column' }}>
          {p.author_url
            ? <Link href={p.author_url} target="_blank" rel="noreferrer">{p.author_name || 'Poster'}</Link>
            : <span style={{ fontWeight: 600 }}>{p.author_name || 'Unknown poster'}</span>}
          <Helper size="xs" style={{ whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }} title={p.author_title || ''}>
            {[p.author_title, p.company, p.location].filter(Boolean).join(' · ')}
          </Helper>
        </div>
        <Tag tone={ageTone} title={ageWhy}>{ageLabel}</Tag>
        {likes && <Tag tone={likes[1]} title={likes[2]}>{likes[0]}</Tag>}
        {p.author_degree ? <Tag tone={p.author_degree === 2 ? 'good' : 'neutral'} title="Distance in your network">{p.author_degree === 1 ? '1st' : p.author_degree === 2 ? '2nd' : '3rd+'}</Tag> : null}
        {p.comments != null && <Tag tone="neutral">{p.comments} comment{p.comments === 1 ? '' : 's'}</Tag>}
        {p.status === 'new' && <Button size="xs" variant="primary" onClick={() => onStatus(p, 'emailed')}>Emailed</Button>}
        {p.status === 'new' && <Button size="xs" variant="ghost" onClick={() => onStatus(p, 'skipped')}>Skip</Button>}
        <Select value={p.status} options={STATUS} onPick={(v) => onStatus(p, v)} width="110px" ariaLabel="Post status" />
      </div>
      {p.roles?.length > 0 && (
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {p.roles.map((r) => <Tag key={r} tone="accent">{r}</Tag>)}
        </div>
      )}
      {p.summary
        ? <div style={{ fontSize: 'var(--t-13)', lineHeight: 1.45 }}><b>Summary:</b> {p.summary}</div>
        : <Helper size="xs">No summary sent.</Helper>}
      <div style={{ whiteSpace: 'pre-wrap', fontSize: 'var(--t-12)', lineHeight: 1.5, color: 'var(--muted)',
        borderLeft: '2px solid var(--card-border)', paddingLeft: 10 }}>{shown}</div>
      <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }}>
        {long && <Button size="xs" variant="ghost" onClick={() => setOpen((v) => !v)}>{open ? 'Less ▴' : 'Full post ▾'}</Button>}
        <Button size="xs" variant="ghost" href={p.post_url} target="_blank" rel="noreferrer">Open post</Button>
        {p.email
          ? <><Mono size="xs">{p.email}</Mono><Button size="xs" variant="ghost" onClick={() => copy(p.email, push, 'Email')}>Copy email</Button></>
          : <Helper size="xs">No email found</Helper>}
        <Button size="xs" variant="ghost" onClick={() => copy(p.text, push, 'Post text')}>Copy text</Button>
        <Button size="xs" variant="ghost" onClick={() => onDelete(p)} title="Remove this post from the list">Delete</Button>
        <Helper size="xs" style={{ marginLeft: 'auto' }}>
          added {agoShort(p.added_at)} ago{p.agent ? ` · by ${p.agent}` : ''}
        </Helper>
      </div>
    </Card>
  )
}
