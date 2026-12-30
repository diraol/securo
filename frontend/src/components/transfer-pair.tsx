import { useState, type ReactNode } from 'react'
import { ChevronDown } from 'lucide-react'
import { useTranslation } from 'react-i18next'

import { TableCell, TableRow } from '@/components/ui/table'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { formatCurrency } from '@/lib/format'
import { listDate } from '@/lib/list-date'
import { cn } from '@/lib/utils'
import type { Transaction } from '@/types'

interface TransferPairProps {
  first: Transaction
  second: Transaction
  mobile: boolean
  columns: number
  dimmed: boolean
  highlighted: boolean
  selected: Set<string>
  onSelect?: (checked: boolean) => void
  children: ReactNode
}

export function TransferPair({
  first, second, mobile, columns, dimmed, highlighted, selected, onSelect, children,
}: TransferPairProps) {
  const { t } = useTranslation()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const { mask } = usePrivacyMode()
  const [open, setOpen] = useState(highlighted)
  const [debit, credit] = first.type === 'debit' ? [first, second] : [second, first]
  const from = credit.transfer_counterpart?.account_name
  const to = debit.transfer_counterpart?.account_name
  const both = selected.has(first.id) && selected.has(second.id)
  const mixed = !both && (selected.has(first.id) || selected.has(second.id))
  const differentCurrencies = debit.currency !== credit.currency
  const amount = (tx: Transaction) => mask(formatCurrency(Math.abs(Number(tx.amount)), tx.currency, locale))
  const date = (tx: Transaction) => new Date(listDate(tx) + 'T00:00:00').toLocaleDateString(dateLocale)

  const checkbox = onSelect && (
    <label className="grid size-11 shrink-0 cursor-pointer place-items-center">
      <input
        type="checkbox"
        aria-label={t('transactions.selectTransferPair', { from, to })}
        className="size-4 cursor-pointer accent-primary"
        checked={both}
        ref={(input) => { if (input) input.indeterminate = mixed }}
        onChange={() => onSelect(!both)}
      />
    </label>
  )
  const summary = (
    <button
      type="button"
      aria-expanded={open}
      onClick={() => setOpen(!open)}
      className={cn(
        'flex min-h-11 flex-1 flex-wrap items-center gap-x-3 gap-y-1 rounded px-2 py-2 text-start text-sm',
        'hover:bg-muted focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
        dimmed && 'dimmed-transfer-text',
      )}
    >
      <ChevronDown className={cn('size-4 shrink-0', !open && '-rotate-90 rtl:rotate-90')} aria-hidden />
      <span>{t('transactions.transfer')}</span>
      <span className="min-w-0 break-words font-medium">{from} → {to}</span>
      <span className="tabular-nums">
        {amount(debit)}{differentCurrencies && ' ' + debit.currency}
        {(differentCurrencies || Number(debit.amount) !== Number(credit.amount)) && (
          <> → {amount(credit)}{differentCurrencies && ' ' + credit.currency}</>
        )}
      </span>
      <span className="text-xs">
        {date(debit)}{listDate(debit) !== listDate(credit) && ' → ' + date(credit)}
      </span>
    </button>
  )
  const background = both || mixed ? 'bg-primary/5' : dimmed ? 'bg-muted/40' : 'bg-card'
  return (
    <>
      {mobile ? (
        <div className={cn('flex items-center border-b border-border', background)}>
          {checkbox}
          {summary}
        </div>
      ) : (
        <TableRow className={background}>
          <TableCell className="p-0">{checkbox}</TableCell>
          <TableCell className="p-0" colSpan={columns}>{summary}</TableCell>
        </TableRow>
      )}
      {open && children}
    </>
  )
}
