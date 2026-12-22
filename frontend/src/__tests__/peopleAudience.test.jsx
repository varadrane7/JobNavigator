// The People screen: tabs with counts, compact rows, and on expand who each person is (audience) and the E-Verify flag.
import { describe, it, expect, vi } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const lead = (o) => ({ id: o.name, name: o.name, status: 'requested', company: 'Acme', title: 'Engineer', score: 50,
  found_on: '2026-11-01', source: 'linkedin_mock', talking_points: [], ...o })
let draftsOn = true
const rows = [
  lead({ name: 'Zed Recruiter', audience: 'recruiter', everify: 'unknown' }),
  lead({ name: 'Ann Alum', audience: 'alum', everify: 'yes',
    follow_up: { n: 1, of: 2, due: true, label: 'follow-up 1 of 2 due' }, last_action_at: '2026-11-10T00:00:00Z' }),
  lead({ name: 'Nora None', audience: null, everify: 'no' }),
  lead({ name: 'Cam Connected', status: 'connected', audience: 'engineer', everify: 'unknown' }),
]

vi.mock('../api', () => ({
  default: {
    get: vi.fn((url, opts) => Promise.resolve({ data:
      url === '/contacts' ? rows.filter((r) => opts.params.status.split(',').includes(r.status))
        : url === '/contacts/invites' ? { sent_today: 0, cap: 8, remaining: 8, over_cap_by: 0, drafts_enabled: draftsOn }
          : url === '/approvals' ? { emails: [], people: [{ id: 'a1', kind: 'send_resume', text: 'Send Cam the file', lead: 'Cam Connected' }], other: [], total: 1 }
            : url === '/hiring-posts' ? { counts: { new: 1 }, posts: [{ id: 'h1', status: 'new', author_name: 'Hal Poster', text: 'We are hiring', post_url: 'https://example.com/p' }] }
              : url === '/quarantine' ? [{ id: 'q1', name: 'Sal Seller', state: 'suspect', reason: 'Sells resume services', evidence: 'pinned offer' }]
                : url === '/outreach/history' ? { days: [] } : {} })),
    patch: vi.fn(() => Promise.resolve({ data: {} })),
    post: vi.fn(() => Promise.resolve({ data: {} })),
  },
}))

import People from '../screens/People'

const tab = (name) => screen.getByRole('button', { name })
const open = (name) => fireEvent.click(screen.getByRole('button', { name: `Details of ${name}` }))
const view = () => render(<MemoryRouter><People /></MemoryRouter>)

describe('People tabs', () => {
  it('opens on To contact when nobody is talking, and lists the other groups on their tabs', async () => {
    rows.push(lead({ name: 'New Nina', status: 'new' }))
    view()
    await waitFor(() => expect(screen.getByText('New Nina')).toBeTruthy())
    expect(screen.getByText('Needs you · 1')).toBeTruthy()
    expect(screen.queryByText('Ann Alum')).toBeNull()
    fireEvent.click(tab('Invite pending · 3'))
    expect(screen.getByText('Ann Alum')).toBeTruthy()
    await waitFor(() => expect(tab('Hiring posts · 1')).toBeTruthy())
    fireEvent.click(tab('Hiring posts · 1'))
    expect(screen.getByText('Hal Poster')).toBeTruthy()
    fireEvent.click(tab('Quarantine · 1'))
    expect(screen.getByText('Sal Seller')).toBeTruthy()
    fireEvent.click(tab('History'))
    await waitFor(() => expect(screen.getByText('Nothing recorded in the last 14 days.')).toBeTruthy())
    rows.pop()
  })

  it('opens on Talking when it has rows, and searches by name', async () => {
    rows.push(lead({ name: 'Rae Replied', status: 'replied' }), lead({ name: 'Ref Ray', status: 'referral', company: 'Other', last_action_at: new Date().toISOString() }),
      lead({ name: 'Old Otto', status: 'referral', company: 'Other', last_action_at: '2026-01-05T00:00:00Z' }))
    view()
    await waitFor(() => expect(screen.getByText('Rae Replied')).toBeTruthy())
    fireEvent.change(screen.getByRole('textbox', { name: 'Search name or company' }), { target: { value: 'other' } })
    expect(screen.queryByText('Rae Replied')).toBeNull()
    expect(screen.getByText('Ref Ray')).toBeTruthy()
    expect(screen.queryByText('Old Otto')).toBeNull()          // an old referral is on Closed
    rows.splice(-3)
  })
})

describe('People rows', () => {
  it('shows the follow-up on the line, audience and E-Verify on expand', async () => {
    view()
    fireEvent.click(await screen.findByRole('button', { name: 'Invite pending · 3' }))
    expect(screen.getByText('follow-up 1 of 2 due')).toBeTruthy()
    expect(screen.queryByText('Alum')).toBeNull()
    open('Ann Alum'); open('Zed Recruiter'); open('Nora None')
    expect(screen.getByText('Alum')).toBeTruthy()
    expect(screen.getByText('E-Verify: yes')).toBeTruthy()
    expect(screen.getAllByText('E-Verify: unknown').length).toBe(1)
    expect(screen.getByText('E-Verify: no')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Follow-up sent' })).toBeTruthy()
    await waitFor(() => expect(screen.getAllByRole('button', { name: 'Draft message' }).length).toBe(1))   // Ann: follow-up due
    fireEvent.click(tab('Messaged · 1'))
    open('Cam Connected')
    expect(screen.getAllByRole('button', { name: 'Draft message' }).length).toBe(1)                       // Cam: connected
  })

  it('hides the Draft message control when the profile has drafts turned off', async () => {
    draftsOn = false
    view()
    fireEvent.click(await screen.findByRole('button', { name: 'Invite pending · 3' }))
    open('Ann Alum')
    await waitFor(() => expect(screen.queryAllByRole('button', { name: 'Draft message' }).length).toBe(0))
    expect(screen.getByRole('button', { name: 'Follow-up sent' })).toBeTruthy()
    draftsOn = true
  })
})
