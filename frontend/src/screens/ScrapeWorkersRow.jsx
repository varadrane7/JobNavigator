import React, { useCallback, useEffect, useState } from 'react'
import api from '../api'
import { Helper, Input, Label, Mono, Pill } from '../ui'
import { agoShort, whenShort } from '../time'

// Settings › Scrape workers: the containers on other machines that run LinkedIn searches
// (backend/scraper/worker_queue.py). The server shows a worker's token once and keeps only its hash.
const CODE = { fontSize: 11.5, userSelect: 'all', overflowWrap: 'anywhere' }
const ROW = { display: 'flex', gap: 8, flexWrap: 'wrap', alignItems: 'center' }

const ago = (iso) => { const t = agoShort(iso); return t === 'now' ? 'just now' : `${t} ago` }

export function workerState(w) {
  const bits = [!w.last_seen_at ? 'never connected' : w.online ? (w.busy ? 'searching' : 'online') : `last seen ${ago(w.last_seen_at)}`]
  if (w.cooling_until) bits.push(`cooling down until ${whenShort(new Date(w.cooling_until))}`)
  if (w.last_result) bits.push(`${w.last_result} (${ago(w.last_result_at)})`)
  return bits.join(' · ')
}

// Run in the JobNavigator folder of the other machine.
export const workerCommand = (made) => 'docker build -t jobnavigator-worker worker/ && docker run -d --name jobnavigator-worker '
  + `--restart unless-stopped -e JN_SERVER_URL=${made.url} -e JN_WORKER_TOKEN=${made.token} jobnavigator-worker`

export default function ScrapeWorkersRow({ flash }) {
  const [workers, setWorkers] = useState(null)
  const [name, setName] = useState('')
  const [made, setMade] = useState(null)
  const [busy, setBusy] = useState('')

  const load = useCallback(() => api.get('/scrape-workers').then((r) => setWorkers(r?.data?.workers || [])).catch(() => {}), [])
  useEffect(() => { load() }, [load])

  const copy = async (text, what) => {
    try { await navigator.clipboard.writeText(text); flash(`${what} copied`) }
    catch { flash('Copy failed: select the text and copy it', true) }
  }
  const add = async () => {
    setBusy('add')
    try { setMade((await api.post('/scrape-workers', { name: name.trim() })).data); setName(''); await load() }
    catch (e) {
      const why = e?.response?.data?.detail
      flash(typeof why === 'string' ? why : 'Could not add the worker: use letters, digits, spaces, dots and dashes', true)
    } finally { setBusy('') }
  }
  const revoke = async (w) => {
    setBusy(w.id)
    try { await api.delete(`/scrape-workers/${w.id}`); if (made?.id === w.id) setMade(null); flash(`${w.name} was revoked`); await load() }
    catch { flash('Could not revoke the worker', true) }
    finally { setBusy('') }
  }

  if (!workers) return <Helper>Loading…</Helper>
  return (
    <div style={{ display: 'grid', gap: 8, minWidth: 0 }}>
      {workers.map((w) => (
        <div key={w.id} style={ROW}>
          <Label>{w.name}</Label>
          <Helper style={{ minWidth: 0 }}>{workerState(w)}</Helper>
          <Pill onClick={() => revoke(w)} disabled={!!busy} ariaLabel={`Revoke ${w.name}`}>{busy === w.id ? 'Revoking…' : 'Revoke'}</Pill>
        </div>
      ))}
      <div style={ROW}>
        <Input value={name} onChange={setName} placeholder="Name, e.g. mac" ariaLabel="Name of the new worker" maxLength={40} style={{ flex: '0 1 180px' }} />
        <Pill onClick={add} disabled={!name.trim() || !!busy} ariaLabel="Add a scrape worker">{busy === 'add' ? 'Adding…' : 'Add worker'}</Pill>
        {workers.length > 0 && <Pill onClick={load} ariaLabel="Refresh the worker list">Refresh</Pill>}
      </div>
      {made && (
        <>
          <Helper>Token of {made.name}, shown once. Run the command in the JobNavigator folder of the other machine.</Helper>
          <Mono style={CODE}>{made.token}</Mono>
          {!String(made.url).startsWith('https://') && (
            <Helper>The worker needs an https address: open the dashboard at its https address, or set JN_PUBLIC_URL, then put that address in the command.</Helper>
          )}
          <Mono style={CODE}>{workerCommand(made)}</Mono>
          <div style={ROW}>
            <Pill onClick={() => copy(made.token, 'Token')} ariaLabel="Copy the worker token">Copy token</Pill>
            <Pill onClick={() => copy(workerCommand(made), 'Command')} ariaLabel="Copy the docker command">Copy command</Pill>
          </div>
        </>
      )}
    </div>
  )
}
