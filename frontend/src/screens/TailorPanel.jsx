import React, { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'
import { downloadName } from '../download'
import { fetchRunOutcome, runFailed, runFailureReason } from '../hooks'
import { track } from '../telemetry'
import { Button, ChoiceCard, FooterRow, HeaderRow, Heading, Helper, Input, Label, Link, ModalPanel, Spinner, Tag, Textarea } from '../ui'

// Two ways to tailor. "Rewrite with AI" (POST /resumes/tailor) has the model reword the résumé from the job
// description; its changes are reviewed in the editor. Pick-only tailoring (POST /resumes/pick-tailor): the model
// only picks approved wordings from the persona's point bank, with a coverage report.
// This panel picks the base résumé (default: the job's lane, as the morning plan sees it), runs it, and links to
// the tailored copy and its PDF. Without a `job` it asks for a pasted job description (opened from a base résumé).

const LANE_LABEL = { 'Full-stack/AI': 'Full-stack & AI', 'Fintech/Banks': 'Fintech & Banks', Backend: 'Backend' }

function Terms({ title, items, tone }) {
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
      <Label>{title} ({items.length})</Label>
      {items.length === 0 ? <Helper>None</Helper> : (
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 5 }}>
          {items.map((t) => (
            <Tag key={t.term} tone={tone} title={[t.skill && t.skill !== t.term ? `as ${t.skill}` : '', t.note || ''].filter(Boolean).join(' · ') || undefined}>
              {t.term}{t.must_have ? ' *' : ''}
            </Tag>
          ))}
        </div>
      )}
    </div>
  )
}

const MODES = [
  ['ai', '✦ Rewrite with AI', 'Rewords your résumé from the job description. You review each change.'],
  ['pick', 'Pick approved wordings', 'Uses only wordings you approved before. No new text.'],
]
const POLL_MS = 3000
const errorText = (e, fallback) => (typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : fallback)

export default function TailorPanel({ job = null, baseId = null, onClose, onDone, onStarted, pushToast, escape = false }) {
  const navigate = useNavigate()
  const [mode, setMode] = useState('ai')
  const [notes, setNotes] = useState('')
  const [jd, setJd] = useState('')         // the pasted job description (no job)
  const [label, setLabel] = useState('')   // what the copy is named after (no job)
  const [runId, setRunId] = useState(null) // the background run being waited for
  const [info, setInfo] = useState(null)
  const [base, setBase] = useState(null)
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let live = true
    api.get('/resumes/pick-tailor/suggest', { params: job ? { job_id: job.id } : {} })
      .then(({ data }) => { if (!live) return; setInfo(data); setBase(baseId || data.default_base_id || data.bases?.[0]?.id || null) })
      .catch((e) => live && setError(e?.response?.data?.detail || 'Could not load base résumés'))
    return () => { live = false }
  }, [job?.id, baseId]) // eslint-disable-line react-hooks/exhaustive-deps

  const finish = (data) => { setResult(data); setRunId(null); setBusy(false); onDone?.(data) }
  const fail = (msg) => { setError(msg); setRunId(null); setBusy(false) }
  // a copy made in the background: read it, with the coverage report a pick-only one stores
  const openCopy = async (id) => {
    const { data } = await api.get(`/resumes/${id}`)
    finish({ ...data, report: data.json_data?._tailor_report })
  }

  useEffect(() => {
    if (!runId) return undefined
    let live = true, timer
    const tick = async () => {
      const out = await fetchRunOutcome(runId, 'tailor_resume')
      if (!live) return
      if (runFailed(out)) { fail(`Tailoring failed: ${runFailureReason(out)}`); return }
      if (out?.status === 'completed') {
        const id = out.meta?.created?.resume_id
        try {
          if (!id) throw new Error('no résumé id')
          await openCopy(id)
        } catch { if (live) fail('The copy is ready, but it could not be opened here. Look under Résumés.') }
        return
      }
      timer = setTimeout(tick, POLL_MS)   // still running, or not known yet
    }
    tick()
    return () => { live = false; clearTimeout(timer) }
  }, [runId]) // eslint-disable-line react-hooks/exhaustive-deps

  const pickMode = (m) => {
    setMode(m); setError('')
    // the Persona is not a résumé, so there is nothing to pick into
    if (m === 'pick' && base === 'persona') setBase(info?.default_base_id || info?.bases?.[0]?.id || null)
  }

  const run = async () => {
    setBusy(true); setError('')
    const ai = mode === 'ai'
    try {
      if (ai) {
        const { data } = await api.post('/resumes/tailor', {
          base_resume_id: base, notes: notes.trim() || undefined,
          ...(job ? { job_id: job.id } : { job_description: jd.trim(), label: label.trim() || undefined }),
        })
        track('tailor_started', { from: job ? 'job' : 'pasted' })
        setRunId(data.run_id)
        onStarted?.(job)
      } else if (job) {
        const { data } = await api.post('/resumes/pick-tailor', { base_resume_id: base, job_id: job.id })
        finish(data)
      } else {
        const { data } = await api.post('/resumes/pick-tailor', { base_resume_id: base, text: jd.trim(), label: label.trim() })
        if (data.state === 'ready') await openCopy(data.resume_id)
        else setRunId(data.run_id)
      }
    } catch (e) {
      fail(e?.response?.status === 409 ? 'This résumé is already being tailored for this job.' : errorText(e, 'Tailoring failed'))
    }
  }

  const download = async () => {
    try {
      const r = await api.get(`/resumes/${result.id}/pdf`, { responseType: 'blob' })
      const url = URL.createObjectURL(r.data)
      const a = document.createElement('a')
      a.href = url; a.download = downloadName(r.headers?.['content-disposition'], 'Resume.pdf')
      document.body.appendChild(a); a.click(); a.remove()
      setTimeout(() => URL.revokeObjectURL(url), 4000)
    } catch { pushToast?.({ kind: 'error', msg: 'Could not download the PDF' }) }
  }

  const openPdf = async () => {
    const w = window.open('', '_blank')
    try {
      const r = await api.get(`/resumes/${result.id}/pdf`, { responseType: 'blob' })
      const url = URL.createObjectURL(new Blob([r.data], { type: 'application/pdf' }))
      if (w) w.location.href = url; else window.open(url, '_blank')
    } catch { if (w) w.close(); pushToast?.({ kind: 'error', msg: 'Could not open the PDF' }) }
  }

  const rep = result?.report
  const cov = rep?.coverage
  const flags = rep?.ai_tone_flags || []
  const stray = rep?.not_from_bank || []
  const ai = mode === 'ai'
  const noBank = !ai && info && !info.has_bank
  const ready = !!info && !!base && !noBank && (!!job || (!!jd.trim() && (ai || !!label.trim())))
  const title = job ? job.title : 'Paste a job description'

  return (
    <ModalPanel width={560} title={`Tailor — ${title}`} onClose={onClose} escape={escape} zIndex={60} style={{ overflow: 'hidden', maxHeight: '86vh', display: 'flex', flexDirection: 'column' }}>
      <HeaderRow align="stretch" pad="20px 24px 16px" style={{ flexDirection: 'column', gap: 5 }}>
        <Label>Tailor a résumé for a job</Label>
        <Heading size={19} className="v2-dialogtitle">{title}</Heading>
        {job?.company && <span style={{ fontSize: 12.5, color: 'var(--text-2)' }}>{job.company}{info?.lane ? ` · lane: ${LANE_LABEL[info.lane] || info.lane}` : ''}</span>}
      </HeaderRow>

      <div style={{ padding: '16px 24px', display: 'flex', flexDirection: 'column', gap: 16, overflowY: 'auto', minHeight: 0 }}>
        {!info && !error && <span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}><Spinner /> <Helper>Loading…</Helper></span>}
        {info && !result && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <div role="radiogroup" aria-label="How to tailor" style={{ display: 'flex', gap: 7, marginBottom: 6 }}>
              {MODES.map(([id, name, hint]) => (
                <ChoiceCard key={id} on={mode === id} disabled={busy} label={name} hint={hint} onClick={() => pickMode(id)} />
              ))}
            </div>
            {!job && (
              <>
                <Label htmlFor="tailor-jd">Job description</Label>
                <Textarea id="tailor-jd" rows={7} value={jd} onChange={setJd} disabled={busy} maxLength={20000} placeholder="Paste the full text of the posting" />
                <Label htmlFor="tailor-label">{ai ? 'Company (optional)' : 'Company'}</Label>
                <Input id="tailor-label" value={label} onChange={setLabel} disabled={busy} maxLength={120} placeholder="Used to name the copy" />
              </>
            )}
            <Label htmlFor="tailor-base">Base résumé</Label>
            <select id="tailor-base" value={base || ''} onChange={(e) => setBase(e.target.value)} disabled={busy}
              style={{ height: 32, fontSize: 13.5, padding: '0 8px', border: '1px solid var(--edge)', borderRadius: 'var(--radius-field)', background: 'var(--surface)', color: 'var(--text)' }}>
              {(info.bases || []).map((b) => <option key={b.id} value={b.id}>{b.name}{b.id === info.default_base_id ? ' (lane default)' : ''}</option>)}
              {ai && info.has_persona && <option value="persona">Persona (your full profile)</option>}
            </select>
            {ai && (
              <>
                <Label htmlFor="tailor-notes">Notes for the AI (optional)</Label>
                <Textarea id="tailor-notes" rows={3} value={notes} onChange={setNotes} disabled={busy} maxLength={2000}
                  placeholder="True facts your résumé leaves out, or what to stress" />
              </>
            )}
            {noBank && <Helper style={{ color: 'var(--dot-bad)' }}>Your Persona has no approved wordings yet. Use Rewrite with AI.</Helper>}
            {busy && <span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}><Spinner /> <Helper>{ai
              ? 'Rewriting your résumé… this takes a minute or two. You can close this: the copy will be under Résumés.'
              : 'Picking bullets, filling the page and scoring base vs tailored… this takes a minute or two.'}</Helper></span>}
          </div>
        )}
        {error && <Helper style={{ color: 'var(--dot-bad)' }}>{error}</Helper>}

        {result && !cov && (
          <>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}><Tag tone="ai">✦ {result.name}</Tag></div>
            <Helper>{result.parent_id
              ? 'The copy is ready. Open it in the editor to review the changes. You can decline any of them.'
              : 'The copy is ready. A copy made from your Persona has no change list, so read it in full.'}</Helper>
            <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap' }}>
              <Link onClick={() => navigate(`/resumes/${result.id}`)}>Review in editor ↗</Link>
              <Link onClick={openPdf}>Open PDF ↗</Link>
              <Link onClick={download}>Download PDF</Link>
            </div>
          </>
        )}
        {result && cov && (
          <>
            <div style={{ display: 'flex', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <Tag tone="ai">✦ {result.name}</Tag>
              <Helper>Coverage {cov.coverage_pct}% of JD terms{rep.used?.added?.length ? ` · ${rep.used.added.length} point(s) added to fill the page` : ''}{rep.used?.trimmed ? ` · ${rep.used.trimmed} trimmed` : ''}</Helper>
            </div>
            {rep.scores && rep.scores.base != null && rep.scores.tailored != null ? (
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', fontSize: 13.5 }}>
                <span>Fit score: base <b>{rep.scores.base}</b> → tailored <b>{rep.scores.tailored}</b></span>
                {rep.scores.tailored >= rep.scores.base
                  ? <Tag tone="good">use the tailored copy</Tag>
                  : <Tag tone="warn">tailored scored lower: send the base résumé</Tag>}
              </div>
            ) : <Helper>Fit score: not available (scoring did not answer)</Helper>}
            <div style={{ display: 'flex', gap: 14, flexWrap: 'wrap' }}>
              <Link onClick={() => navigate(`/resumes/${result.id}`)}>Open in editor ↗</Link>
              <Link onClick={openPdf}>Open PDF ↗</Link>
              <Link onClick={download}>Download PDF</Link>
            </div>
            <Terms title="Covered" items={cov.covered || []} tone="good" />
            <Terms title="Missing, you have it (could add)" items={cov.missing_have || []} tone="warn" />
            <Terms title="Missing, not on your profile" items={cov.missing_not_have || []} tone="bad" />
            <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
              <Label>AI-tone flags ({flags.length})</Label>
              {flags.length === 0 ? <Helper>None</Helper> : flags.map((f, i) => <Helper key={i}>{f.where}: {f.issue}</Helper>)}
            </div>
            {stray.length > 0 && (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                <Label>Text not from the bank ({stray.length})</Label>
                {stray.map((f, i) => <Helper key={i} style={{ color: 'var(--dot-bad)' }}>{f.where}: {f.text}</Helper>)}
              </div>
            )}
            <Helper>* = must-have in the posting. Core skills: {(rep.used?.core_skills || []).join(', ') || 'none'}</Helper>
          </>
        )}
      </div>

      <FooterRow variant="wide">
        <Helper>{ai ? 'AI writes this text. Check it before you send it.' : 'No model-written text reaches the résumé'}</Helper>
        <Button variant="secondary" size="sm" onClick={onClose} style={{ marginLeft: 'auto' }}>{result ? 'Close' : 'Cancel'}</Button>
        {!result && <Button variant="ai" size="sm" busy={busy} disabled={!ready || busy} onClick={run}>{ai ? '✦ Rewrite' : '✦ Tailor'}</Button>}
      </FooterRow>
    </ModalPanel>
  )
}
