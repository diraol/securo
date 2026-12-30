import { useId, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { Button } from '@/components/ui/button'
import { DatePickerInput } from '@/components/ui/date-picker-input'
import { Dialog, DialogContent, DialogDescription, DialogHeader, DialogTitle, DialogTrigger } from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useDateLocale, useDisplayLocale } from '@/hooks/use-display-locale'
import { usePrivacyMode } from '@/hooks/use-privacy-mode'
import { statementCheckpoints } from '@/lib/api'
import { localeSeparators } from '@/lib/format'
import type { Account, AccountStatement, StatementMovement } from '@/types'

type Props = { account: Pick<Account, 'id' | 'currency'>; canWrite: boolean }

export function StatementCheckpoints(props: Props) {
  const { t } = useTranslation()
  return (
    <Dialog>
      <DialogTrigger asChild>
        <Button variant="outline" size="sm" className="min-h-11 sm:min-h-0">
          {t('checkpoints.title')}
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[90dvh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>{t('checkpoints.title')}</DialogTitle>
          <DialogDescription>{t('checkpoints.basis')}</DialogDescription>
        </DialogHeader>
        <StatementReview {...props} />
      </DialogContent>
    </Dialog>
  )
}

function StatementReview({ account, canWrite }: Props) {
  const { t } = useTranslation()
  const { mask } = usePrivacyMode()
  const locale = useDisplayLocale()
  const dateLocale = useDateLocale()
  const dateId = useId()
  const amountId = useId()
  const [cutoff, setCutoff] = useState('')
  const [amount, setAmount] = useState('')
  const queryClient = useQueryClient()
  const key = ['accounts', account.id, 'statement-checkpoints']
  const history = useQuery({
    queryKey: key,
    queryFn: () => statementCheckpoints.history(account.id),
    refetchOnMount: 'always',
  })
  const comparison = useMutation({
    mutationFn: (statement: AccountStatement) => statementCheckpoints.compare(account.id, statement),
  })
  const confirmation = useMutation({
    mutationFn: (body: AccountStatement & { preview: string }) => statementCheckpoints.confirm(account.id, body),
    onSettled: () => {
      comparison.reset()
      return queryClient.invalidateQueries({ queryKey: key })
    },
  })
  const review = comparison.data
  const pending = comparison.isPending || confirmation.isPending
  const decimal = localeSeparators(locale).decimal
  // Keep the signed amount as text from input to confirmation, including cents.
  const closing = amount.trim().replace(decimal, '.')
  const valid = /^[-+]?\d{1,13}(\.\d{1,2})?$/.test(closing)
  const display = (value: string | null) => value === null ? '—' : mask(value.replace('.', decimal))
  const day = (value: string) => new Date(value + 'T00:00:00').toLocaleDateString(dateLocale)
  const reset = () => {
    comparison.reset()
    confirmation.reset()
  }
  const movements = (items: StatementMovement[]) => (
    <ul className="max-h-52 space-y-1 overflow-y-auto py-2 text-sm">
      {items.map(row => (
        <li key={row.transaction_id} className="flex flex-wrap justify-between gap-2">
          <span>{day(row.booked_on)} · {t(`checkpoints.${row.opening && row.status === 'posted' ? 'opening' : row.status}`)}</span>
          <bdi className="tabular-nums">{display(row.amount)}</bdi>
        </li>
      ))}
    </ul>
  )

  return (
    <>
      <form className="space-y-3" onSubmit={event => {
        event.preventDefault()
        if (!valid || !cutoff || pending) return
        reset()
        comparison.mutate({ cutoff, closing })
      }}>
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1">
            <Label htmlFor={dateId}>{t('checkpoints.cutoff')}</Label>
            <DatePickerInput id={dateId} className="min-h-11 w-full" disabled={pending}
              value={cutoff} onChange={value => { reset(); setCutoff(value) }} />
          </div>
          <div className="space-y-1">
            <Label htmlFor={amountId}>{t('checkpoints.closing')} ({account.currency})</Label>
            <Input id={amountId} inputMode="decimal" dir="ltr" autoComplete="off" required
              className="min-h-11" value={amount} disabled={pending} aria-invalid={!!amount && !valid}
              onChange={event => { reset(); setAmount(event.target.value) }} />
          </div>
        </div>
        {amount && !valid && <p role="alert" className="text-sm">{t('checkpoints.invalid')}</p>}
        <Button disabled={!cutoff || !valid || pending} className="min-h-11">
          {t('checkpoints.compare')}
        </Button>
      </form>

      {comparison.isError && <p role="alert">{t('checkpoints.compareError')}</p>}
      {confirmation.isError && <p role="alert">{t('checkpoints.confirmError')}</p>}
      {confirmation.isSuccess && <p role="status">{t('checkpoints.saved')}</p>}
      {review && (
        <div className="space-y-3 rounded-lg border p-3 text-sm">
          <dl className="grid grid-cols-[1fr_auto] gap-2 tabular-nums">
            <dt>{t('checkpoints.closing')} ({review.currency})</dt><dd dir="ltr">{display(review.closing)}</dd>
            <dt>{t('checkpoints.booked')}</dt><dd dir="ltr">{display(review.booked)}</dd>
            <dt>{t('checkpoints.difference')}</dt><dd dir="ltr">{display(review.difference)}</dd>
            {review.provisional && <>
              <dt>{t('checkpoints.provider')}</dt><dd dir="ltr">{display(review.provider_balance)}</dd>
            </>}
          </dl>
          <p role="status">
            {review.booked === null ? t('checkpoints.inconclusive')
              : review.preview ? t('checkpoints.matched') : review.provisional ? null : t('checkpoints.changed')}
          </p>
          {review.provisional && <p>{t('checkpoints.provisional')}</p>}
          <details open>
            <summary className="min-h-11 cursor-pointer py-3 font-medium">{t('checkpoints.movements')}</summary>
            {movements(review.movements)}
          </details>
          {canWrite && review.preview && (
            <Button className="min-h-11" disabled={pending} onClick={() => {
              if (review.preview) confirmation.mutate({
                cutoff: review.cutoff, closing: review.closing, preview: review.preview,
              })
            }}>
              {t('checkpoints.confirm')}
            </Button>
          )}
        </div>
      )}
      {history.isError && <p role="alert">{t('checkpoints.historyError')}</p>}
      {history.data && history.data.length > 0 && (
        <section className="space-y-2 text-sm">
          <h3 className="font-semibold">{t('checkpoints.history')}</h3>
          {history.data.map(row => (
            <details key={row.id} className="border-t">
              <summary className="min-h-11 cursor-pointer py-3">
                {day(row.cutoff)} · <bdi>{display(row.closing)} {row.currency}</bdi> · {t(`checkpoints.${row.status}`)}
              </summary>
              <p className="text-muted-foreground">{new Date(row.reviewed_at).toLocaleString(dateLocale)}</p>
              {movements(row.evidence)}
            </details>
          ))}
        </section>
      )}
    </>
  )
}
