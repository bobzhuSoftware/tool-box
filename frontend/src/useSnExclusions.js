import { useEffect, useRef, useState } from 'react'

// Per-user customer exclusion: the customer list (name, aliases, category) plus the manual corrections to its
// result. `config.analysis[i]` holds the derived aliases and warnings of `config.entries[i]`.
// `api` is the authorized JSON helper of useSnLinks.
export default function useSnExclusions(api) {
  const [config, setConfig] = useState({ enabled: true, entries: [], previous_entries: [], overrides: [], analysis: [] })
  const [loaded, setLoaded] = useState(false)
  const [error, setError] = useState('')
  const [saving, setSaving] = useState(false)
  const latest = useRef(config)

  useEffect(() => {
    api('/api/servicenow/exclusions').then((res) => {
      if (res.ok) {
        latest.current = res.data
        setConfig(res.data)
        setLoaded(true)
        setError('')
      } else if (res.error) setError(res.error)
    })
  }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // Saves `patch` merged into the current config; the screen updates first, then the server's cleaned copy
  // replaces it. Resolves to { ok, error }.
  const save = async (patch) => {
    const next = { ...latest.current, ...patch }
    latest.current = next
    setConfig(next)
    setSaving(true)
    const res = await api('/api/servicenow/exclusions', 'POST', next)
    setSaving(false)
    if (!res.ok) {
      setError(res.error || '保存失败')
      return { ok: false, error: res.error }
    }
    setError('')
    // Keep newer local edits if another save started meanwhile.
    if (latest.current === next) {
      latest.current = res.data
      setConfig(res.data)
    }
    return { ok: true, error: '' }
  }

  // action: 'keep' | 'exclude' | null (back to what the rules decided)
  const setOverride = (number, action) => {
    const rest = latest.current.overrides.filter((o) => o.number !== number)
    const existing = latest.current.overrides.find((o) => o.number === number)
    return save({ overrides: action ? [...rest, { number, action, at: existing?.action === action ? existing.at : '' }] : rest })
  }

  // Teaches the list another writing of a customer; the server saves it and returns the new config.
  const addAlias = async (name, alias) => {
    const res = await api('/api/servicenow/exclusions/alias', 'POST', { name, alias })
    if (!res.ok) {
      setError(res.error || '保存失败')
      return { ok: false, error: res.error }
    }
    setError('')
    latest.current = res.data
    setConfig(res.data)
    return { ok: true, error: '' }
  }

  return { config, loaded, error, saving, save, setOverride, addAlias, api }
}
