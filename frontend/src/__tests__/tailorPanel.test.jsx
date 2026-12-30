// The Tailor panel: the AI rewrite is the default and runs in the background; pick-only needs approved wordings.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import api from '../api'
import TailorPanel from '../screens/TailorPanel'

vi.mock('../api', () => ({ default: { get: vi.fn(), post: vi.fn() } }))

const job = { id: 'j1', title: 'Engineer', company: 'Acme' }
let info, copy, run
const open = (props = {}) => render(<MemoryRouter><TailorPanel job={job} onClose={vi.fn()} {...props} /></MemoryRouter>)
const button = (name) => screen.getByRole('button', { name })
const off = (el) => el.disabled || el.getAttribute('aria-disabled') === 'true'

beforeEach(() => {
  info = { lane: 'Backend', default_base_id: 'b1', bases: [{ id: 'b1', name: 'Backend' }, { id: 'b2', name: 'Other' }], has_bank: false, has_persona: true }
  copy = { id: 'r9', name: 'Backend → Acme', parent_id: 'b1', json_data: { summary: 's' } }
  run = { status: 'completed', meta: { created: { resume_id: 'r9' } } }
  api.get.mockImplementation((url) => Promise.resolve({ data: url.startsWith('/monitor/run/') ? run : url.startsWith('/resumes/pick-tailor') ? info : copy }))
  api.post.mockResolvedValue({ data: { run_id: 'run1', state: 'making' } })
})

describe('TailorPanel', () => {
  it('rewrites with AI by default, without a point bank, and links to the editor', async () => {
    const onStarted = vi.fn()
    open({ onStarted })
    fireEvent.change(await screen.findByLabelText('Notes for the AI (optional)'), { target: { value: ' KYC work ' } })
    fireEvent.click(button('✦ Rewrite'))
    expect(await screen.findByText('Review in editor ↗')).toBeTruthy()
    expect(api.post).toHaveBeenCalledWith('/resumes/tailor', { base_resume_id: 'b1', notes: 'KYC work', job_id: 'j1' })
    expect(onStarted).toHaveBeenCalledWith(job)
    expect(screen.getByText('✦ Backend → Acme')).toBeTruthy()
  })

  it('says why a run failed', async () => {
    run = { status: 'failed', error: 'model signed out' }
    open()
    await screen.findByLabelText('Base résumé')
    fireEvent.click(button('✦ Rewrite'))
    expect(await screen.findByText('Tailoring failed: model signed out')).toBeTruthy()
    expect(off(button('✦ Rewrite'))).toBe(false)
  })

  it('keeps pick-only off until the Persona has approved wordings, and never offers the Persona there', async () => {
    open()
    await screen.findByRole('option', { name: 'Persona (your full profile)' })
    fireEvent.change(screen.getByLabelText('Base résumé'), { target: { value: 'persona' } })
    fireEvent.click(screen.getByRole('radio', { name: /Pick approved wordings/ }))
    expect(screen.getByLabelText('Base résumé').value).toBe('b1')
    expect(screen.queryByRole('option', { name: 'Persona (your full profile)' })).toBeNull()
    expect(off(button('✦ Tailor'))).toBe(true)
  })

  it('takes a pasted job description from a base résumé', async () => {
    open({ job: null, baseId: 'b2' })
    const jd = await screen.findByLabelText('Job description')
    expect(screen.getByLabelText('Base résumé').value).toBe('b2')
    expect(off(button('✦ Rewrite'))).toBe(true)
    fireEvent.change(jd, { target: { value: 'We need Go.' } })
    fireEvent.click(button('✦ Rewrite'))
    await screen.findByText('Review in editor ↗')
    expect(api.post).toHaveBeenCalledWith('/resumes/tailor', { base_resume_id: 'b2', job_description: 'We need Go.' })
  })

  it('pick-only on pasted text needs a company, then waits for the run and shows its report', async () => {
    info.has_bank = true
    copy.json_data._tailor_report = { coverage: { coverage_pct: 80 }, used: {} }
    open({ job: null, baseId: 'b1' })
    fireEvent.change(await screen.findByLabelText('Job description'), { target: { value: 'We need Go.' } })
    fireEvent.click(screen.getByRole('radio', { name: /Pick approved wordings/ }))
    expect(off(button('✦ Tailor'))).toBe(true)
    fireEvent.change(screen.getByLabelText('Company'), { target: { value: 'Globex' } })
    fireEvent.click(button('✦ Tailor'))
    await waitFor(() => expect(screen.getByText(/Coverage 80%/)).toBeTruthy())
    expect(api.post).toHaveBeenCalledWith('/resumes/pick-tailor', { base_resume_id: 'b1', text: 'We need Go.', label: 'Globex' })
  })
})
