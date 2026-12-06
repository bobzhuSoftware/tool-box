import { useEffect, useState } from 'react'
import { confidenceLabel, effectiveCount, exclusionTitle } from './serviceNowUtils'

// short description with its customer part (the second `_`-separated part) highlighted
function Description({ text }) {
  const parts = text.split('_')
  if (parts.length < 2) return <span>{text}</span>
  return (
    <span>
      {parts[0]}_<mark className="sn-ex-customer">{parts[1]}</mark>{parts.length > 2 ? `_${parts.slice(2).join('_')}` : ''}
    </span>
  )
}

// Second look at what the customer exclusion decided for one list: tick a ticket to overrule the list.
// `value` is the stored count with its classified records; the rows stay where the list put them.
// Doubtful rows come first: excluded by a spelling/order match ("待复核"), kept but resembling a customer ("疑似").
const DOUBT_FIRST = { review: 0, suspect: 0 }
const doubtFirst = (rows) => [...rows].sort((a, b) => (DOUBT_FIRST[a.confidence] ?? 1) - (DOUBT_FIRST[b.confidence] ?? 1))

export default function ServiceNowExclusionReview({ title, value, overrides, onOverride, onAddAlias, onClose }) {
  const [tab, setTab] = useState('excluded')
  const [learned, setLearned] = useState({}) // ticket number -> true once its customer writing became an alias
  useEffect(() => {
    const onKey = (e) => { if (e.key === 'Escape') onClose() }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  const excluded = doubtFirst(value.items.filter((it) => it.excluded))
  const kept = doubtFirst(value.items.filter((it) => !it.excluded))
  const rows = tab === 'excluded' ? excluded : kept
  const action = tab === 'excluded' ? 'keep' : 'exclude'
  const doubts = (list) => list.filter((it) => it.confidence === 'review' || it.confidence === 'suspect').length

  // The customer writing of this ticket becomes an alias of the listed customer it resembles, so the next
  // refresh matches it for sure; a suspect ticket is excluded right away.
  const learn = async (it) => {
    const res = await onAddAlias(it.matched, it.customer)
    if (!res.ok) return
    setLearned((l) => ({ ...l, [it.number || it.short_description]: true }))
    if (!it.excluded && it.number) onOverride(it.number, 'exclude')
  }

  return (
    <div className="sn-modal-backdrop" onMouseDown={(e) => { if (e.target === e.currentTarget) onClose() }}>
      <div className="sn-modal sn-modal-xl" role="dialog" aria-modal="true" aria-label="客户排除复核">
        <div className="sn-modal-title">客户排除复核：{title}</div>
        <p className="sn-hint">
          实际计入 <strong>{effectiveCount(value, overrides)}</strong> 条（{exclusionTitle(value, overrides)}）。
          客户取 short description 以 _ 分隔的第二段（高亮部分）。勾选可以覆盖名单的判断，结果会保存，下次刷新仍然有效。
        </p>
        {value.note && <p className="sn-mig-warn">{value.note}</p>}
        <div className="sn-tabs">
          <button className={`sn-tab ${tab === 'excluded' ? 'active' : ''}`} onClick={() => setTab('excluded')}>
            已排除 ({excluded.length}{doubts(excluded) ? `，待复核 ${doubts(excluded)}` : ''})
          </button>
          <button className={`sn-tab ${tab === 'kept' ? 'active' : ''}`} onClick={() => setTab('kept')}>
            已保留 ({kept.length}{doubts(kept) ? `，疑似 ${doubts(kept)}` : ''})
          </button>
        </div>
        {rows.length === 0 ? (
          <p className="sn-links-empty">没有记录。</p>
        ) : (
          <table className="sn-ex-table">
            <thead>
              <tr>
                <th>编号</th>
                <th>Short description</th>
                <th>{tab === 'excluded' ? '命中的名单项' : '疑似的名单项'}</th>
                <th>{tab === 'excluded' ? '误筛，恢复计入' : '漏筛，强制排除'}</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((it, i) => {
                const doubt = it.confidence === 'review' || it.confidence === 'suspect'
                return (
                  <tr key={`${it.number}-${i}`} className={overrides[it.number] === action ? 'sn-ex-changed' : ''}>
                    <td className="sn-ex-number">{it.number || '—'}</td>
                    <td><Description text={it.short_description} /></td>
                    <td>
                      {it.matched ? (
                        <>
                          {it.matched}{it.category ? ` · ${it.category}` : ''}
                          {doubt && <span className={`sn-ex-conf sn-ex-conf-${it.confidence}`}>{confidenceLabel(it, true).trim()}</span>}
                          {doubt && <div className="sn-hint">{it.reason}</div>}
                          {doubt && it.customer && onAddAlias && (
                            learned[it.number || it.short_description]
                              ? <div className="sn-hint">已把「{it.customer}」加为别名</div>
                              : <button className="btn-outline btn-sm" onClick={() => learn(it)}>
                                  加为「{it.matched}」的别名{it.excluded ? '' : '并排除'}
                                </button>
                          )}
                        </>
                      ) : '—'}
                    </td>
                    <td>
                      <input
                        type="checkbox"
                        checked={overrides[it.number] === action}
                        disabled={!it.number}
                        onChange={(e) => onOverride(it.number, e.target.checked ? action : null)}
                      />
                    </td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        )}
        <div className="sn-links-form-actions">
          <button className="btn-primary sn-btn" onClick={onClose}>关闭</button>
        </div>
      </div>
    </div>
  )
}
