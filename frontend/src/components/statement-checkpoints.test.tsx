import { beforeEach, describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithProviders } from '@/test/utils'
import { statementCheckpoints } from '@/lib/api'
import { StatementCheckpoints } from './statement-checkpoints'

vi.mock('@/lib/api', () => ({
  statementCheckpoints: { compare: vi.fn(), confirm: vi.fn(), history: vi.fn() },
}))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDateLocale: () => 'en-US',
}))
vi.mock('@/components/ui/date-picker-input', () => ({
  DatePickerInput: ({ id, onChange }: { id: string; onChange: (value: string) => void }) => (
    <button type="button" id={id} onClick={() => onChange('2026-01-31')}>January 31</button>
  ),
}))

const account = { id: 'checking', currency: 'EUR' }
const statement = { cutoff: '2026-01-31', closing: '-10.00' }
const match = {
  ...statement, currency: 'EUR', booked: '-10.00', difference: '0.00',
  provisional: false, provider_balance: null, movements: [], preview: 'token', revision: 0,
}
const checkpoint = {
  ...statement, currency: 'EUR', id: 'review', revision: 1, user_id: 'user',
  reviewed_at: '2026-02-01T00:00:00Z', evidence: [], status: 'matched' as const,
}

async function openReview(canWrite: boolean) {
  const { user } = renderWithProviders(<StatementCheckpoints account={account} canWrite={canWrite} />)
  await user.click(screen.getByRole('button', { name: 'Statement check' }))
  await user.click(screen.getByLabelText('Closing date'))
  await user.type(screen.getByLabelText('Statement balance (EUR)'), statement.closing)
  await user.click(screen.getByRole('button', { name: 'Compare' }))
  return user
}

describe('statement checkpoints', () => {
  beforeEach(() => {
    vi.resetAllMocks()
    vi.mocked(statementCheckpoints.history).mockResolvedValue([])
    vi.mocked(statementCheckpoints.compare).mockResolvedValue(match)
    vi.mocked(statementCheckpoints.confirm).mockResolvedValue(checkpoint)
  })

  it('requires a separate confirmation and refreshes the history', async () => {
    vi.mocked(statementCheckpoints.history).mockResolvedValueOnce([]).mockResolvedValue([checkpoint])
    const user = await openReview(true)
    const confirm = await screen.findByRole('button', { name: 'Confirm match' })
    expect(statementCheckpoints.compare).toHaveBeenCalledWith(account.id, statement)
    expect(statementCheckpoints.confirm).not.toHaveBeenCalled()
    await user.click(confirm)
    expect(statementCheckpoints.confirm).toHaveBeenCalledWith(account.id, { ...statement, preview: 'token' })
    expect(await screen.findByText('Review saved')).toBeInTheDocument()
    expect(await screen.findByText(/Balances match/)).toBeInTheDocument()
  })

  it('hides confirmation on edit', async () => {
    const user = await openReview(true)
    await screen.findByRole('button', { name: 'Confirm match' })
    await user.clear(screen.getByLabelText('Statement balance (EUR)'))
    expect(screen.queryByRole('button', { name: 'Confirm match' })).toBeNull()
    await user.keyboard('1.001')
    expect(screen.getByRole('button', { name: 'Compare' })).toBeDisabled()
  })

  it('allows viewers to compare without confirming', async () => {
    await openReview(false)
    expect(await screen.findByText('Balances match')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Confirm match' })).toBeNull()
  })

  it('shows the separate provider balance on a provisional review', async () => {
    vi.mocked(statementCheckpoints.compare).mockResolvedValue({
      ...match, preview: null, provisional: true, provider_balance: '-12.00',
    })
    await openReview(true)
    expect(await screen.findByText('-12.00')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Confirm match' })).toBeNull()
  })
})
