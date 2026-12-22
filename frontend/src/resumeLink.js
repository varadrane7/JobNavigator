import api from './api'

// "Copy public link": get-or-create the résumé's public link (one per résumé + job) and copy its url.
// A tailored copy passes its job_id so the link is labelled with the company.
export async function copyResumeLink(resumeId, jobId, push) {
  try {
    const body = { resume: String(resumeId) }
    if (jobId) body.job_id = String(jobId)
    const { data } = await api.post('/resume-links', body)
    try { await navigator.clipboard.writeText(data.url) }
    catch { push({ kind: 'error', msg: 'Clipboard unavailable' }); return }
    const n = data.opens || 0
    push({ kind: 'success', msg: data.created_now ? 'New link copied' : `Link copied · ${n} open${n === 1 ? '' : 's'}` })
  } catch { push({ kind: 'error', msg: 'Could not create the link' }) }
}
