// Today: the apply list, approvals grouped by owner, and the one line on what happened today.
import { describe, it, expect, vi } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { tzDateKey } from '../time'

vi.mock('../api', () => ({
  default: {
    get: vi.fn((url) => Promise.resolve({ data:
      url === '/plan/today' ? { apply: [{ id: 'j1', title: 'Backend Engineer', company: 'Acme', url: 'https://example.com/j' }], target: 5, applied_today: 1 }
        : url === '/approvals' ? { emails: [{ id: 'a1', kind: 'send_email', text: 'Email Pat' }], people: [], other: [{ id: 'a2', kind: 'interview_prep', text: 'Prep' }], total: 2 }
          : { days: [{ date: tzDateKey(), counts: { invited: 3, email_sent: 1 }, events: [] }] } })),
    patch: vi.fn(), post: vi.fn(), delete: vi.fn(),
  },
}))

import api from '../api'
import Today from '../screens/Today'

describe('Today', () => {
  it('lists jobs, grouped approvals and today so far', async () => {
    render(<MemoryRouter><Today /></MemoryRouter>)
    await waitFor(() => expect(screen.getByText('Backend Engineer')).toBeTruthy())
    await waitFor(() => expect(screen.getByText('Needs your approval · 2')).toBeTruthy())
    expect(screen.getByText('Emails · 1')).toBeTruthy()
    expect(screen.getByText('Other · 1')).toBeTruthy()
    await waitFor(() => expect(screen.getByText(/Today so far: 3 invites · 0 messages · 0 replies · 1 email sent · 0 replies in/)).toBeTruthy())
    expect(screen.queryByText(/Sent today/)).toBeNull()
  })

  it('Applied on an apply ask marks its job applied and reloads the approvals', async () => {
    const asks = vi.fn().mockResolvedValueOnce({ data: { emails: [], people: [], other: [{ id: 'a3', kind: 'apply', text: 'Fresh', job_id: 'j9', title: 'SRE', company: 'Beta' }] } })
      .mockResolvedValue({ data: { emails: [], people: [], other: [] } })
    const get = api.get.getMockImplementation()
    api.get.mockImplementation((url) => (url === '/approvals' ? asks() : url === '/plan/today' ? Promise.resolve({ data: { apply: [], target: 5, applied_today: 0 } }) : get(url)))
    api.patch.mockResolvedValue({ data: {} })
    render(<MemoryRouter><Today /></MemoryRouter>)
    fireEvent.click(await screen.findByRole('button', { name: 'Applied' }))
    await waitFor(() => expect(screen.getByText('Needs your approval · 0')).toBeTruthy())
    expect(api.patch).toHaveBeenCalledWith('/jobs/j9', { status: 'applied' })
    expect(api.post).not.toHaveBeenCalled()
  })
})
