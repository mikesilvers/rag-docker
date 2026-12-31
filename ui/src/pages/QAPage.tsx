import { useState, useEffect, useRef } from 'react'
import ReactMarkdown, { type Components } from 'react-markdown'
import { api, CollectionInfo, Citation } from '../api/client'
import { useRole } from '../context/AuthContext'
import { useQueryConfig } from '../context/QueryConfigContext'
import CitationsPanel from '../components/CitationsPanel'

// An answer loads no image and links nowhere: the model can be told to write
// either, and its address could carry the question to another site (#1158,
// #1179). An image shows its description, a link its text.
const PLAIN_ANSWER: Components = {
  img: ({ alt }) => <>{alt}</>,
  a: ({ children }) => <>{children}</>,
}

export default function QAPage() {
  const { role } = useRole()
  // The selected collection lives in the context because the retrieval
  // settings are stored per collection and must follow the selection.
  const { collection, setCollection, config } = useQueryConfig()
  const [collections, setCollections] = useState<CollectionInfo[]>([])
  const [question, setQuestion] = useState('')
  const [loading, setLoading] = useState(false)
  const [answer, setAnswer] = useState('')
  // What `answer` begins with when code, not a model, wrote it (#1107).
  const [referenceText, setReferenceText] = useState('')
  const [citations, setCitations] = useState<Citation[] | null>(null)
  const [showCitations, setShowCitations] = useState(false)
  const [latency, setLatency] = useState<{ ret: number; llm: number } | null>(null)
  const [error, setError] = useState('')
  // A failed collection list is shown, not swallowed (#379).
  const [listError, setListError] = useState('')
  // The list loaded and the account can use no collection. False while the list
  // is loading and after a first load that failed (#1128).
  const [noCollections, setNoCollections] = useState(false)
  // Each query belongs to a request generation (#511). A new question or a
  // collection change starts a new one; only the current generation's query
  // may show its answer or error, or end the loading state.
  const generation = useRef(0)

  // Loads the collection list, on opening the page and from the failed-list
  // alert's Retry (#575). A collection already chosen, here or on the Retrieval
  // page, is kept; the first one is selected only when none is. The choice is
  // read when the list arrives, not when the load started (#593).
  function loadCollections() {
    api.getCollections().then(r => {
      setCollections(r.collections)
      setListError('')
      setNoCollections(r.collections.length === 0)
      if (r.collections.length > 0) setCollection(c => c || r.collections[0].name)
    }).catch((e: unknown) => setListError(`Could not load the collections: ${e instanceof Error ? e.message : String(e)}`))
  }

  useEffect(() => {
    loadCollections()
    // Runs once; a collection already chosen on the Retrieval page is kept.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function submit() {
    // The same gate as the Ask button, so Ctrl+Enter cannot start a second query.
    if (loading || !question.trim() || !collection) return
    const ticket = ++generation.current
    setLoading(true)
    setError('')
    setAnswer('')
    setReferenceText('')
    setCitations(null)
    setLatency(null)
    try {
      const result = await api.query({
        question,
        collection,
        retrieval_mode: config.retrieval_mode,
        top_k: config.top_k,
        alpha: config.alpha,
        include_citations: showCitations,
        response_format: role === 'end_user' ? 'end_user' : 'engineer',
      })
      if (ticket !== generation.current) return
      setAnswer(result.answer)
      setReferenceText(result.reference_text ?? '')
      setCitations(result.citations)
      setLatency({ ret: result.retrieval_latency_ms, llm: result.llm_latency_ms })
    } catch (e: unknown) {
      if (ticket !== generation.current) return
      setError(e instanceof Error ? e.message : String(e))
    } finally {
      if (ticket === generation.current) setLoading(false)
    }
  }

  // The result on screen and any query in flight belong to the previous
  // collection: clear the one and drop the other, so nothing from it is shown
  // under the new selection (#511).
  function changeCollection(name: string) {
    generation.current++
    setLoading(false)
    setError('')
    setAnswer('')
    setReferenceText('')
    setCitations(null)
    setLatency(null)
    setCollection(name)
  }

  function handleKeyDown(e: React.KeyboardEvent<HTMLTextAreaElement>) {
    if (e.key === 'Enter' && e.ctrlKey) {
      e.preventDefault()
      submit()
    }
  }

  // The rest of the answer is a model's. Empty when no model was asked.
  const modelAnswer = answer.slice(referenceText.length)

  return (
    <div className="max-w-3xl mx-auto">
      <h1 className="text-2xl font-bold mb-6">Ask a Question</h1>
      <div className="flex gap-3 mb-3">
        <select value={collection} onChange={e => changeCollection(e.target.value)} className="border rounded px-3 py-2 text-sm flex-1">
          {collections.map(c => <option key={c.name} value={c.name}>{c.name} ({c.object_count} chunks)</option>)}
        </select>
        {role !== 'end_user' && (
          <select value={config.retrieval_mode} disabled className="border rounded px-3 py-2 text-sm bg-gray-50 text-gray-500">
            <option value={config.retrieval_mode}>{["hnsw", "flat"].includes(config.retrieval_mode) ? "Vector — existing index" : config.retrieval_mode}</option>
          </select>
        )}
      </div>
      {listError && (
        <p role="alert" className="text-red-600 text-sm mb-3">
          {listError}
          <button type="button" onClick={() => loadCollections()} className="ml-2 underline hover:text-red-800">Retry</button>
        </p>
      )}
      {noCollections && !listError && (
        <p className="text-gray-600 text-sm mb-3">No collections yet: import documents, or ask an AI Engineer for access.</p>
      )}
      <textarea
        value={question}
        onChange={e => setQuestion(e.target.value)}
        onKeyDown={handleKeyDown}
        placeholder="Type your question… (Ctrl+Enter to submit)"
        rows={3}
        className="w-full border rounded px-3 py-2 text-sm mb-3 resize-none focus:outline-hidden focus:ring-2 focus:ring-blue-300"
      />
      <div className="flex items-center gap-4 mb-4">
        <button
          onClick={submit}
          disabled={loading || !question.trim()}
          className="bg-blue-600 text-white px-5 py-2 rounded text-sm disabled:opacity-50 hover:bg-blue-700"
        >
          {loading ? 'Thinking…' : 'Ask'}
        </button>
        <label className="flex items-center gap-2 text-sm text-gray-600">
          <input type="checkbox" checked={showCitations} onChange={e => setShowCitations(e.target.checked)} />
          Show source citations
        </label>
      </div>
      {error && <p className="text-red-600 text-sm mb-3">{error}</p>}
      {answer && (
        <div className="bg-white border rounded p-4">
          {/* Exact text: shown as it is, never read as Markdown (#1107). */}
          {referenceText && (
            <div data-testid="reference-text" className="text-sm whitespace-pre-wrap break-words mb-3">{referenceText}</div>
          )}
          {modelAnswer && (
            <div className="prose prose-sm max-w-none">
              <ReactMarkdown components={PLAIN_ANSWER}>{modelAnswer}</ReactMarkdown>
            </div>
          )}
          {modelAnswer && latency && (
            <p className="text-xs text-gray-400 mt-3">
              Retrieved in {latency.ret}ms · Generated in {latency.llm}ms
            </p>
          )}
          {modelAnswer && showCitations && citations && <CitationsPanel citations={citations} />}
        </div>
      )}
    </div>
  )
}
