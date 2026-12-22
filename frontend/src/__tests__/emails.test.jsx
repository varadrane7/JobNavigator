// Hiring-post tags, and the Emails screen: its tabs, approvals, Done / Snooze.
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { ageTag, likesTag } from '../PostCard'
import Emails from '../screens/Emails'

const now = new Date().toISOString()
const data = {
  '/approvals': { emails: [{ id: 'a1', kind: 'send_email', text: 'Ask for a chat', draft: { to: ['pat@example.com'], subject: 'Hello', body: 'Hi' } }], people: [], other: [], total: 1 },
  '/emails/threads': [
    { id: 't1', subject: 'Onsite times', from_name: 'Pat', state: 'needs_reply', next_step: 'Send times', last_at: now },
    { id: 't2', subject: 'Waiting on them', state: 'waiting', due_on: '2026-01-01' },
    { id: 't3', subject: 'Old news', state: 'done' },
  ],
  '/emails/sent': [
    { id: 's1', subject: 'No word yet', to: ['a@example.com'], sent_at: now, answered: false, follow_up_due: '2026-01-02' },
    { id: 's2', subject: 'They wrote back', to: ['b@example.com'], sent_at: now, answered: true },
  ],
  '/applications': { total: 2, applications: [
    { id: 'p1', company: 'Acme', title: 'Engineer', status: 'interview', next_action: 'Send thank-you', next_action_date: '2026-01-03' },
    { id: 'p2', company: 'Gone', title: 'Engineer', status: 'rejected', next_action_date: '2026-01-03' },
  ] },
  '/outreach/history': { days: [{ date: '2026-12-01', counts: { email_sent: 2 }, events: [{ at: now, what: 'sent', text: 'Emailed Pat' }] }] },
}

vi.mock('../api', () => ({
  default: {
    get: vi.fn((url) => Promise.resolve({ data: data[url] })),
    patch: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
  },
}))
import api from '../api'

const tab = (name) => screen.getByRole('button', { name })

describe('Emails tabs', () => {
  it('shows approvals, the inbox first, and the other lists on their tabs', async () => {
    render(<Emails />)
    await waitFor(() => expect(screen.getByText('Onsite times')).toBeTruthy())
    expect(screen.getByText('Needs you · 1')).toBeTruthy()
    expect(screen.queryByText('Waiting on them')).toBeNull()
    expect(screen.queryByText('Old news')).toBeNull()

    fireEvent.click(tab('Waiting · 2'))
    expect(screen.getByText('Waiting on them')).toBeTruthy()
    expect(screen.getByText('No word yet')).toBeTruthy()
    expect(screen.queryByText('They wrote back')).toBeNull()

    fireEvent.click(tab('Sent · 2'))
    expect(screen.getByText('They wrote back')).toBeTruthy()

    fireEvent.click(tab('Applications · 1'))
    expect(screen.getByText('Acme')).toBeTruthy()
    expect(screen.queryByText('Gone')).toBeNull()

    fireEvent.click(tab('History'))
    await waitFor(() => expect(screen.getByText('Emailed Pat')).toBeTruthy())
    expect(api.get).toHaveBeenCalledWith('/outreach/history', { params: { days: 14, lane: 'email' } })
  })

  it('marks a thread done through PATCH', async () => {
    render(<Emails />)
    await waitFor(() => expect(screen.getByText('Onsite times')).toBeTruthy())
    fireEvent.click(screen.getAllByRole('button', { name: 'Done' }).at(-1))
    await waitFor(() => expect(screen.queryByText('Onsite times')).toBeNull())
    expect(api.patch).toHaveBeenCalledWith('/emails/threads/t1', { state: 'done' })
  })
})

describe('Emails tags', () => {
  it('flags age against the one-day target', () => {
    const now = new Date().toISOString()
    expect(ageTag({ posted_at: now, checks: { age_hours: 3 } })[1]).toBe('good')
    expect(ageTag({ posted_at: now, checks: { age_hours: 30 } })[1]).toBe('warn')
    expect(ageTag({ checks: { age_hours: null } })[0]).toBe('Age unknown')
  })
  it('flags likes against the 100-like target', () => {
    expect(likesTag({ likes: 99 })).toEqual(['99 likes', 'good', 'Under 100 likes'])
    expect(likesTag({ likes: 1 })[0]).toBe('1 like')
    expect(likesTag({ likes: 100 })[1]).toBe('warn')
    expect(likesTag({ likes: null })).toBeNull()
  })
})
