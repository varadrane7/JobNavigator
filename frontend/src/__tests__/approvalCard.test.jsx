// The ask card: nothing is sent without the confirm step, and not while the résumé is being made.
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'
import ApprovalCard from '../ApprovalCard'

const ask = (o) => ({ id: 'a1', kind: 'send_email', text: 'Referral ask', lead: 'Pat (Acme)', title: 'Engineer', company: 'Acme',
  draft: { to: ['pat@example.com'], subject: 'Re: The role', body: 'Hi Pat', in_reply_to: '<m@x>' },
  resume: { id: 'r1', name: 'Base → Acme', state: 'ready', url: 'https://example.com/r' }, ...o })
const card = (a, onSend = vi.fn(() => Promise.resolve())) => {
  render(<ApprovalCard a={a} onSend={onSend} onResolve={vi.fn()} onSaved={vi.fn()} onCopy={vi.fn()} />)
  return onSend
}

describe('ApprovalCard', () => {
  it('sends only after the confirm step that names the recipient', () => {
    const onSend = card(ask())
    expect(screen.getByText('Reply in thread: The role')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'View résumé' }).getAttribute('href')).toBe('https://example.com/r')
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    expect(onSend).not.toHaveBeenCalled()
    expect(screen.getByText('Send to pat@example.com?')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Yes, send' }))
    expect(onSend).toHaveBeenCalledTimes(1)
  })

  it('keeps Send off while the résumé is being made', () => {
    const onSend = card(ask({ resume: { name: 'Base → Acme', state: 'making' } }))
    expect(screen.getByText('still being made')).toBeTruthy()
    const send = screen.getByRole('button', { name: 'Send' })
    expect(send.getAttribute('aria-disabled') === 'true' || send.disabled).toBe(true)
    fireEvent.click(send)
    expect(screen.queryByRole('button', { name: 'Yes, send' })).toBeNull()
    expect(onSend).not.toHaveBeenCalled()
  })

  it('says the base résumé is used when tailoring failed, and still allows sending', () => {
    card(ask({ resume: { name: 'Base', state: 'failed' } }))
    expect(screen.getByText('failed: base used')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    expect(screen.getByRole('button', { name: 'Yes, send' })).toBeTruthy()
  })

  it('an apply ask has the posting link and Applied / Skip / Snooze, no Done', () => {
    const onJob = vi.fn()
    const onResolve = vi.fn()
    const a = { id: 'a2', kind: 'apply', text: 'Fresh', job_id: 'j1', title: 'Engineer', company: 'Acme', job_url: 'https://example.com/j' }
    render(<ApprovalCard a={a} onResolve={onResolve} onJob={onJob} />)
    expect(screen.getByText('Apply now')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Open posting' }).getAttribute('href')).toBe('https://example.com/j')
    expect(screen.queryByRole('button', { name: 'Done' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Applied' }))
    fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
    expect(onJob.mock.calls.map((c) => c[1])).toEqual(['applied', 'skip'])
    fireEvent.click(screen.getByRole('button', { name: 'Snooze 1 day' }))
    expect(onResolve).toHaveBeenCalledWith(a, 'snooze')
  })
})
