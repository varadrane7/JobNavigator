import React from 'react'
import { describe, it, expect, vi, afterEach } from 'vitest'
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react'
import ScrapeWorkersRow, { workerState } from '../screens/ScrapeWorkersRow'
import api from '../api'
vi.mock('../api', () => ({ default: { get: vi.fn(), post: vi.fn(), delete: vi.fn() } }))
afterEach(() => { cleanup(); vi.resetAllMocks() })

const mac = { id: 'w1', name: 'mac', online: true, busy: false, last_seen_at: new Date().toISOString(), cooling_until: null, last_result: null }

describe('scrape workers', () => {
  it('shows the token and the command once after adding, and revokes', async () => {
    api.get.mockResolvedValueOnce({ data: { workers: [] } }).mockResolvedValue({ data: { workers: [mac] } })
    api.post.mockResolvedValue({ data: { id: 'w1', name: 'mac', token: 'jnw_t', url: 'https://jobs.example.com' } })
    api.delete.mockResolvedValue({ data: { ok: true } })
    const flash = vi.fn()
    render(<ScrapeWorkersRow flash={flash} />)
    fireEvent.change(await screen.findByLabelText('Name of the new worker'), { target: { value: 'mac' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add a scrape worker' }))
    expect(await screen.findByText('jnw_t')).toBeTruthy()
    expect(api.post).toHaveBeenCalledWith('/scrape-workers', { name: 'mac' })
    expect(screen.getByText(/JN_SERVER_URL=https:\/\/jobs.example.com -e JN_WORKER_TOKEN=jnw_t/)).toBeTruthy()
    fireEvent.click(await screen.findByRole('button', { name: 'Revoke mac' }))
    await waitFor(() => expect(api.delete).toHaveBeenCalledWith('/scrape-workers/w1'))
    await waitFor(() => expect(screen.queryByText('jnw_t')).toBeNull())
  })
  it('says when a worker is resting', () => {
    expect(workerState({ last_seen_at: null })).toBe('never connected')
    expect(workerState({ ...mac, cooling_until: '2026-12-24T12:00:00Z', last_result: '20 rows, 2 pages, then 429', last_result_at: mac.last_seen_at }))
      .toMatch(/^online · cooling down until .+ · 20 rows, 2 pages, then 429 \(just now\)$/)
  })
})
