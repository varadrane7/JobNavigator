import React, { useEffect, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import api from '../api'
import { downloadName } from '../download'
import { Button, FooterRow, HeaderRow, Heading, Helper, Label, Link, ModalPanel, Spinner, Tag } from '../ui'

// Pick-only tailoring (POST /resumes/pick-tailor): the model only picks approved wordings from the
// persona's point bank; this panel picks the base résumé (default: the job's lane, as the morning plan
// sees it), runs it, and shows the coverage report with links to the tailored copy and its PDF.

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

export default function TailorPanel({ job, onClose, onDone, pushToast }) {
  const navigate = useNavigate()
  const [info, setInfo] = useState(null)
  const [base, setBase] = useState(null)
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState(null)
  const [error, setError] = useState('')

  useEffect(() => {
    let live = true
    api.get('/resumes/pick-tailor/suggest', { params: { job_id: job.id } })
      .then(({ data }) => { if (!live) return; setInfo(data); setBase(data.default_base_id || data.bases?.[0]?.id || null) })
      .catch((e) => live && setError(e?.response?.data?.detail || 'Could not load base résumés'))
    return () => { live = false }
  }, [job.id])

  const run = async () => {
    setBusy(true); setError('')
    try {
      const { data } = await api.post('/resumes/pick-tailor', { base_resume_id: base, job_id: job.id })
      setResult(data)
      onDone?.(data)
    } catch (e) {
      setError(typeof e?.response?.data?.detail === 'string' ? e.response.data.detail : 'Tailoring failed')
    } finally { setBusy(false) }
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

  return (
    <ModalPanel width={560} title={`Tailor — ${job.title}`} onClose={onClose} escape={false} zIndex={60} style={{ overflow: 'hidden', maxHeight: '86vh', display: 'flex', flexDirection: 'column' }}>
      <HeaderRow align="stretch" pad="20px 24px 16px" style={{ flexDirection: 'column', gap: 5 }}>
        <Label>Tailor from the point bank · picks approved wordings only</Label>
        <Heading size={19} className="v2-dialogtitle">{job.title}</Heading>
        {job.company && <span style={{ fontSize: 12.5, color: 'var(--text-2)' }}>{job.company}{info?.lane ? ` · lane: ${LANE_LABEL[info.lane] || info.lane}` : ''}</span>}
      </HeaderRow>

      <div style={{ padding: '16px 24px', display: 'flex', flexDirection: 'column', gap: 16, overflowY: 'auto', minHeight: 0 }}>
        {!info && !error && <span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}><Spinner /> <Helper>Loading…</Helper></span>}
        {info && !result && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <Label htmlFor="tailor-base">Base résumé</Label>
            <select id="tailor-base" value={base || ''} onChange={(e) => setBase(e.target.value)} disabled={busy}
              style={{ height: 32, fontSize: 13.5, padding: '0 8px', border: '1px solid var(--edge)', borderRadius: 'var(--radius-control)', background: 'var(--surface)', color: 'var(--text)' }}>
              {(info.bases || []).map((b) => <option key={b.id} value={b.id}>{b.name}{b.id === info.default_base_id ? ' (lane default)' : ''}</option>)}
            </select>
            {!info.has_bank && <Helper style={{ color: 'var(--dot-bad)' }}>The persona has no point bank yet, so tailoring cannot run.</Helper>}
            {busy && <span style={{ display: 'inline-flex', gap: 8, alignItems: 'center' }}><Spinner /> <Helper>Picking bullets, filling the page and scoring base vs tailored… this takes a minute or two.</Helper></span>}
          </div>
        )}
        {error && <Helper style={{ color: 'var(--dot-bad)' }}>{error}</Helper>}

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
        <Helper>No model-written text reaches the résumé</Helper>
        <Button variant="secondary" size="sm" onClick={onClose} style={{ marginLeft: 'auto' }}>{result ? 'Close' : 'Cancel'}</Button>
        {!result && <Button variant="ai" size="sm" busy={busy} disabled={!base || busy || (info && !info.has_bank)} onClick={run}>✦ Tailor</Button>}
      </FooterRow>
    </ModalPanel>
  )
}
