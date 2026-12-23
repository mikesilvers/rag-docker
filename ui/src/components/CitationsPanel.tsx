import { Citation } from '../api/client'

function clock(seconds: number): string {
  const s = Math.floor(seconds)
  const mmss = `${String(Math.floor(s / 60) % 60).padStart(2, '0')}:${String(s % 60).padStart(2, '0')}`
  return s >= 3600 ? `${Math.floor(s / 3600)}:${mmss}` : mmss
}

// The document's date, or else the day it was added, and the passage's page or time, when known (#1108).
function origin(c: Citation): string {
  const parts: string[] = []
  if (c.transcript) parts.push('transcript')
  if (c.source_date) parts.push(c.source_date)
  else if (c.added_at) parts.push(`added on ${new Date(c.added_at).toLocaleDateString()}`)
  if (c.page !== undefined) parts.push(`page ${c.page}`)
  if (c.start_seconds !== undefined) {
    parts.push(clock(c.start_seconds) + (c.end_seconds !== undefined ? `–${clock(c.end_seconds)}` : ''))
  }
  return parts.join(' · ')
}

export default function CitationsPanel({ citations }: { citations: Citation[] }) {
  return (
    <div className="mt-4 border-t pt-4">
      <h3 className="text-sm font-semibold text-gray-600 mb-2">Sources</h3>
      <div className="space-y-2">
        {citations.map((c, i) => (
          <div key={i} className="text-xs bg-gray-50 border rounded p-2">
            <div className="flex justify-between mb-1">
              <span className="font-medium">
                {c.link
                  ? <a href={c.link} target="_blank" rel="noopener noreferrer" className="text-blue-600 hover:underline">{c.source_file}</a>
                  : c.source_file}
              </span>
              <span className="text-gray-500">chunk {c.chunk_index} · score {c.score === null ? 'n/a' : c.score.toFixed(3)}</span>
            </div>
            {origin(c) && <p className="text-gray-500 mb-1">{origin(c)}</p>}
            <p className="text-gray-700 italic">{c.excerpt}</p>
          </div>
        ))}
      </div>
    </div>
  )
}
