import { useEffect, useMemo, useRef, useState } from 'react'

const POLL_MS = 3000

function useDashboard() {
  const [data, setData] = useState(null)
  const [error, setError] = useState(null)
  const [updatedAt, setUpdatedAt] = useState(null)

  useEffect(() => {
    let cancelled = false
    async function load() {
      try {
        const res = await fetch('/api/dashboard?limit=25')
        if (!res.ok) throw new Error(`dashboard ${res.status}`)
        const body = await res.json()
        if (!cancelled) {
          setData(body)
          setUpdatedAt(new Date())
          setError(null)
        }
      } catch (err) {
        if (!cancelled) setError(err.message)
      }
    }
    load()
    const timer = setInterval(load, POLL_MS)
    return () => {
      cancelled = true
      clearInterval(timer)
    }
  }, [])

  return { data, error, updatedAt }
}

function Stat({ label, value, hint }) {
  return (
    <div className="stat">
      <div className="stat-label">{label}</div>
      <div className="stat-value">{value}</div>
      {hint ? <div className="stat-hint">{hint}</div> : null}
    </div>
  )
}

function Map({ partners, pending }) {
  const box = useMemo(() => {
    if (!partners.length) return null
    const lats = partners.map((p) => p.lat)
    const lons = partners.map((p) => p.lon)
    const pad = 0.01
    return {
      minLat: Math.min(...lats) - pad,
      maxLat: Math.max(...lats) + pad,
      minLon: Math.min(...lons) - pad,
      maxLon: Math.max(...lons) + pad,
    }
  }, [partners])

  if (!box) return <div className="empty">No partners yet.</div>
  const W = 720
  const H = 420
  const x = (lon) => ((lon - box.minLon) / (box.maxLon - box.minLon)) * W
  const y = (lat) => H - ((lat - box.minLat) / (box.maxLat - box.minLat)) * H

  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="map" role="img" aria-label="Partner positions and pending pickups">
      <rect x="0" y="0" width={W} height={H} fill="#0f172a" />
      {partners.map((p) => {
        const load = p.capacity ? p.active_orders / p.capacity : 0
        const fill = p.status !== 'online' ? '#475569' : load >= 1 ? '#f97316' : load > 0 ? '#facc15' : '#22c55e'
        return <circle key={p.id} cx={x(p.lon)} cy={y(p.lat)} r={3} fill={fill} opacity={p.status === 'online' ? 0.9 : 0.35} />
      })}
      {pending.map((o) => (
        <circle key={`o-${o.id}`} cx={x(o.pickup_lon)} cy={y(o.pickup_lat)} r={4} fill="none" stroke="#38bdf8" strokeWidth="1.5" />
      ))}
    </svg>
  )
}

export default function App() {
  const { data, error, updatedAt } = useDashboard()
  const firstSeen = useRef(Date.now())
  const metrics = data?.metrics
  const partners = data?.partners ?? []
  const pending = data?.pending_orders ?? []
  const recent = data?.recent_assignments ?? []

  const online = partners.filter((p) => p.status === 'online').length
  const assignedOpen = metrics?.orders?.assigned ?? 0
  const delivered = metrics?.orders?.delivered ?? 0

  return (
    <div className="app">
      <header>
        <div>
          <h1>Delivery allocation</h1>
          <p className="sub">
            strategy <code>{data?.strategy ?? '...'}</code>
            {updatedAt ? ` · updated ${updatedAt.toLocaleTimeString()}` : ''}
            {error ? ` · ${error}` : ''}
          </p>
        </div>
        <div className="legend">
          <span><i className="dot idle" /> idle</span>
          <span><i className="dot partial" /> part loaded</span>
          <span><i className="dot full" /> at capacity</span>
          <span><i className="dot offline" /> offline</span>
          <span><i className="ring" /> pending order</span>
        </div>
      </header>

      <section className="stats">
        <Stat label="Pending orders" value={metrics?.orders?.pending ?? 0} />
        <Stat label="Assigned, open" value={assignedOpen} hint={`${delivered} delivered`} />
        <Stat label="Assignments / min" value={metrics?.assignments_last_minute ?? 0} />
        <Stat label="p95 allocation" value={`${metrics?.p95_latency_ms ?? 0} ms`} hint={`p50 ${metrics?.p50_latency_ms ?? 0} ms`} />
        <Stat label="Partners online" value={`${online}/${partners.length}`} />
        <Stat
          label="Double assignments"
          value={metrics?.double_assignments ?? 0}
          hint={`over capacity: ${metrics?.over_capacity_partners ?? 0}`}
        />
      </section>

      <section className="panel">
        <h2>Fleet</h2>
        <Map partners={partners} pending={pending} />
      </section>

      <section className="panel">
        <h2>Recent assignments</h2>
        {recent.length === 0 ? (
          <div className="empty">Nothing assigned yet. POST /dispatch or /orders/&#123;id&#125;/allocate.</div>
        ) : (
          <table>
            <thead>
              <tr>
                <th>order</th>
                <th>partner</th>
                <th>distance</th>
                <th>latency</th>
                <th>outcome</th>
              </tr>
            </thead>
            <tbody>
              {recent.map((a) => (
                <tr key={a.id}>
                  <td>#{a.order_id}</td>
                  <td>{a.partner_name}</td>
                  <td>{a.distance_m ? `${Math.round(a.distance_m)} m` : '-'}</td>
                  <td>{a.latency_ms ? `${a.latency_ms.toFixed(1)} ms` : '-'}</td>
                  <td className={a.outcome}>{a.outcome}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
      </section>
    </div>
  )
}
