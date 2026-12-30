/**
 * The transfer badge in the transactions list names the linked account
 * (#810).
 *
 * The list marked every transfer row with a bare "Transfer" badge, so a
 * page full of transfers said nothing about what each row is connected
 * to. The list API now fills `transfer_counterpart` on each transfer
 * row, and the badge adds the other leg's account, as a link to it.
 * Rows whose counterpart the server could not resolve keep the plain badge.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { act, screen, waitFor } from '@testing-library/react'

import TransactionsPage from '@/pages/transactions'
import { MobileTransactionRow } from '@/components/mobile-transaction-row'
import { createTestQueryClient, renderWithProviders, t } from '@/test/utils'
import type { Account, Transaction } from '@/types'

const api = vi.hoisted(() => ({
  transactions: { transferPair: vi.fn(), getTransferGrouping: vi.fn(), saveTransferGrouping: vi.fn(), getTransferVisibility: vi.fn(), saveTransferVisibility: vi.fn(), list: vi.fn(), update: vi.fn(), delete: vi.fn(), create: vi.fn() },
  categories: { list: vi.fn(), listIncludingHidden: vi.fn() },
  categoryGroups: { list: vi.fn(), listIncludingHidden: vi.fn() },
  fiscal: { taxIdKinds: vi.fn(), jurisdictions: vi.fn(), productFields: vi.fn() },
  accounts: {
    get: vi.fn(), list: vi.fn(), bills: vi.fn(), summary: vi.fn(),
    update: vi.fn(), runningBalance: vi.fn(),
  },
  recurring: { list: vi.fn() },
  payees: { list: vi.fn() },
  admin: { accountingMode: vi.fn() },
  groups: { get: vi.fn(), list: vi.fn() },
  rules: { list: vi.fn(), create: vi.fn() },
  reconciliation: { suggestions: vi.fn() },
  currencies: { list: vi.fn() },
  settings: { attachments: vi.fn() },
}))

vi.mock('@/lib/api', () => ({
  transactions: api.transactions,
  categories: api.categories,
  categoryGroups: api.categoryGroups,
  fiscal: api.fiscal,
  accounts: api.accounts,
  recurring: api.recurring,
  payees: api.payees,
  admin: api.admin,
  groups: api.groups,
  rules: api.rules,
  reconciliation: api.reconciliation,
  currencies: api.currencies,
  settings: api.settings,
}))
const viewport = vi.hoisted(() => ({ mobile: false, workspaceId: 'ws-1' }))
vi.mock('@/hooks/use-mobile', () => ({ useIsMobile: () => viewport.mobile }))
vi.mock('@/hooks/use-display-locale', () => ({
  useDisplayLocale: () => 'en-US',
  useDisplayLocaleSettled: () => true,
  useDisplayLocaleFailed: () => false,
  useDateLocale: () => 'en-US',
}))
vi.mock('@/hooks/use-privacy-mode', () => ({
  usePrivacyMode: () => ({ mask: (value: string) => value, privacyMode: false, MASK: '***' }),
}))
vi.mock('@/contexts/auth-context', () => ({
  useAuth: () => ({ user: { id: 'user-1', preferences: { currency_display: 'BRL' } } }),
}))
vi.mock('@/contexts/workspace-context', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/contexts/workspace-context')>()
  return { ...actual, useWorkspace: () => ({ current: { id: viewport.workspaceId }, canWrite: true, hasModule: () => true }) }
})
vi.mock('@/contexts/collection-filter-context', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/contexts/collection-filter-context')>(),
  useCollectionFilter: () => ({
    collections: [], activeCollectionId: null, activeCollection: null,
    setActiveCollectionId: () => {}, activeAccountIds: null, activeWalletIds: null,
  }),
}))

const TOOLTIP = 'Transfers are excluded from report and dashboard totals'

function tx(over: Partial<Transaction> & { id: string; description: string }): Transaction {
  return {
    user_id: 'user-1', account_id: 'acc-1', category_id: null, category: null,
    external_id: null, original_description: null, amount: 1, currency: 'BRL',
    date: '2026-10-08', type: 'debit', source: 'manual', status: 'posted',
    payee: null, payee_id: null, payee_name: null, notes: null,
    transfer_pair_id: null, transfer_counterpart: null, amount_primary: null,
    fx_rate_used: null, fx_fallback: false, installment_number: null,
    total_installments: null, installment_total_amount: null,
    installment_purchase_date: null, installment_series_id: null, bill_id: null,
    effective_bill_date: null, splits: [], is_ignored: false,
    ...over,
    reporting_date_override: over.reporting_date_override ?? null,
  }
}

const pair = 'pair-1'
const rows: Transaction[] = [
  tx({
    id: 'tx-out', description: 'Transfer out', transfer_pair_id: pair,
    transfer_counterpart: { account_id: 'acc-2', account_name: 'Savings' },
  }),
  tx({
    id: 'tx-in', description: 'Transfer in', type: 'credit',
    transfer_pair_id: pair,
    transfer_counterpart: { account_id: 'acc-1', account_name: 'Checking' },
  }),
  // The server could not resolve this leg's counterpart: old badge stays.
  tx({ id: 'tx-plain', description: 'Transfer plain', transfer_pair_id: 'pair-2' }),
  tx({ id: 'tx-groceries', description: 'GROCERIES' }),
]

async function renderPage(route = '/transactions', queryClient = createTestQueryClient()) {
  return renderWithProviders(<TransactionsPage />, { route, path: '/transactions', queryClient })
}

beforeEach(() => {
  vi.clearAllMocks()
  viewport.mobile = false
  viewport.workspaceId = 'ws-1'
  vi.setSystemTime(new Date('2026-10-20T12:00:00'))
  api.rules.list.mockResolvedValue([])
  api.transactions.transferPair.mockResolvedValue(null)
  api.transactions.getTransferGrouping.mockResolvedValue(false)
  api.transactions.saveTransferGrouping.mockResolvedValue(undefined)
  api.transactions.getTransferVisibility.mockResolvedValue('normal')
  api.transactions.saveTransferVisibility.mockResolvedValue(undefined)
  api.transactions.list.mockResolvedValue({ items: rows, total: rows.length, page: 1, limit: 50 })
  api.categories.list.mockResolvedValue([])
  api.categories.listIncludingHidden.mockResolvedValue([])
  api.categoryGroups.list.mockResolvedValue([])
  api.categoryGroups.listIncludingHidden.mockResolvedValue([])
  api.accounts.list.mockResolvedValue([])
  api.recurring.list.mockResolvedValue([])
  api.payees.list.mockResolvedValue([])
  api.admin.accountingMode.mockResolvedValue(false)
  api.groups.list.mockResolvedValue([])
  api.reconciliation.suggestions.mockResolvedValue([])
  api.currencies.list.mockResolvedValue([])
  api.settings.attachments.mockResolvedValue(false)
})

describe('transfer rows in the transactions list', () => {
  it('names the account each row is linked to', async () => {
    await renderPage()

    const outLink = await screen.findByRole('link', { name: 'Savings' })
    expect(outLink).toHaveAttribute('href', '/accounts/acc-2')
    const inLink = await screen.findByRole('link', { name: 'Checking' })
    expect(inLink).toHaveAttribute('href', '/accounts/acc-1')
    // The name sits inside the existing "Transfer" badge, which keeps its
    // label and its explanation tooltip.
    const outBadge = outLink.parentElement!
    expect(outBadge).toHaveTextContent('Transfer')
    expect(outBadge.querySelector(`[title="${TOOLTIP}"]`)).not.toBeNull()

    // A row whose counterpart the server could not resolve keeps the plain
    // badge: the "Transfer" word, no name, no link to follow.
    const plainRow = (await screen.findByText('Transfer plain')).closest('div[class*="flex"]')!
    expect(plainRow).toHaveTextContent('Transfer')
    expect(plainRow.querySelector('a[href^="/accounts/"]')).toBeNull()
  })

  it('opens the linked account from the badge', async () => {
    const { user } = await renderPage()

    await user.click(await screen.findByRole('link', { name: 'Savings' }))

    // The click navigates to /accounts/acc-2; this test mounts the page
    // only under /transactions, so the list unmounts with the route.
    await waitFor(() => expect(screen.queryByText('Transfer out')).not.toBeInTheDocument())
  })

  it('names the linked account next to the account on the mobile row', () => {
    const checking = { id: 'acc-1', name: 'Checking', display_name: null, type: 'checking' } as unknown as Account
    renderWithProviders(
      <MobileTransactionRow
        tx={rows[0]}
        account={checking}
        groupName={undefined}
        selected={false}
        selectable={false}
        canWrite={true}
        highlighted={false}
        locale="en-US"
        userCurrency="BRL"
        onSelect={() => {}}
        onClick={() => {}}
      />,
    )

    // rows[0] is linked to 'Savings': the name is visible text on the row,
    // so it works on touch, not only as a hover tooltip.
    expect(screen.getByText('Checking')).toBeInTheDocument()
    expect(screen.getByText('Savings')).toBeInTheDocument()
  })

  it('offers to make a transaction recurring from the mobile row', async () => {
    const onMakeRecurring = vi.fn()
    const { user } = renderWithProviders(
      <MobileTransactionRow
        tx={rows[3]}
        account={undefined}
        groupName={undefined}
        selected={false}
        selectable={false}
        canWrite={true}
        highlighted={false}
        locale="en-US"
        userCurrency="BRL"
        onSelect={() => {}}
        onClick={() => {}}
        onMakeRecurring={onMakeRecurring}
      />,
    )

    // The phone list has no context menu, so the action is a button on the
    // row itself, with a label a screen reader can announce.
    await user.click(screen.getByRole('button', { name: t('transactions.makeRecurring') }))

    expect(onMakeRecurring).toHaveBeenCalledWith(rows[3])
  })

  it('opens the bill form from the mobile list', async () => {
    viewport.mobile = true
    const { user } = await renderPage()

    // The phone list has no context menu: the row button is the only way in.
    // Only the plain row gets one, so there is a single button to press.
    await user.click(
      await screen.findByRole('button', { name: t('transactions.makeRecurring') }),
    )

    expect(await screen.findByText(t('recurring.makeFromTransaction'))).toBeInTheDocument()
  })

  it('shows no bill action on the row when the page does not offer it', () => {
    renderWithProviders(
      <MobileTransactionRow
        tx={rows[3]}
        account={undefined}
        groupName={undefined}
        selected={false}
        selectable={false}
        canWrite={false}
        highlighted={false}
        locale="en-US"
        userCurrency="BRL"
        onSelect={() => {}}
        onClick={() => {}}
      />,
    )

    expect(
      screen.queryByRole('button', { name: t('transactions.makeRecurring') }),
    ).not.toBeInTheDocument()
  })
})


describe('transfer visibility', () => {
  it.each([false, true])('dims linked rows only and keeps selection available (mobile: %s)', async (mobile) => {
    viewport.mobile = mobile
    api.transactions.getTransferVisibility.mockResolvedValue('dimmed')
    const { user } = await renderPage()
    const description = await screen.findByText('Transfer out')
    const row = description.closest(mobile ? 'div[class*="border-b"]' : 'tr')!
    expect(row).toHaveClass('bg-muted/40')
    expect(row).toHaveTextContent('Transfer')
    expect(row.querySelector('.font-bold.tabular-nums')).toHaveClass('dimmed-transfer-text')
    const grocery = screen.getByText('GROCERIES').closest(mobile ? 'div[class*="border-b"]' : 'tr')!
    expect(grocery).not.toHaveClass('bg-muted/40')
    const checkbox = screen.getByRole('checkbox', { name: 'Transfer out' })
    await user.click(checkbox)
    expect(checkbox).toBeChecked()
    expect(row).toHaveClass('bg-primary/5')
  })

  it('uses the server filter on the first request and reveals transfers with one click', async () => {
    api.transactions.getTransferGrouping.mockResolvedValue(true)
    api.transactions.getTransferVisibility.mockResolvedValue('hidden')
    const { user } = await renderPage()
    const show = await screen.findByRole('button', { name: 'Show transfers' })
    await waitFor(() => expect(api.transactions.list).toHaveBeenCalledTimes(1))
    expect(api.transactions.list).toHaveBeenLastCalledWith(expect.objectContaining({
      exclude_transfers: true, collapse_transfers: undefined,
    }))
    expect(screen.getByRole('switch', { name: 'Collapse linked transfers' })).toBeDisabled()
    await user.click(show)
    await waitFor(() => expect(api.transactions.saveTransferVisibility).toHaveBeenCalledWith('ws-1', 'normal'))
    expect(api.transactions.list.mock.calls.at(-1)![0].exclude_transfers).toBeUndefined()
    expect(api.transactions.list.mock.calls.at(-1)![0].collapse_transfers).toBe(true)
  })

  it('keeps a pending save scoped to the workspace where it started', async () => {
    api.transactions.getTransferVisibility.mockImplementation(async (id: string) => id === 'ws-1' ? 'hidden' : 'dimmed')
    let finish!: () => void
    api.transactions.saveTransferVisibility.mockReturnValue(new Promise<void>((resolve) => { finish = resolve }))
    const queryClient = createTestQueryClient()
    queryClient.setDefaultOptions({ queries: { gcTime: Infinity, retry: false } })
    const { user, rerender } = await renderPage('/transactions', queryClient)
    await user.click(await screen.findByRole('button', { name: 'Show transfers' }))
    await waitFor(() => expect(api.transactions.saveTransferVisibility).toHaveBeenCalledWith('ws-1', 'normal'))
    viewport.workspaceId = 'ws-2'
    rerender(<TransactionsPage />)
    await waitFor(() => expect(screen.getByRole('combobox', { name: 'Transfer visibility' })).toHaveTextContent('Dimmed'))
    await act(async () => finish())
    await waitFor(() => expect(queryClient.getQueryData(['transfer-visibility', 'user-1', 'ws-1'])).toBe('normal'))
    expect(screen.getByRole('combobox', { name: 'Transfer visibility' })).toHaveTextContent('Dimmed')
  })

  it('overrides Hidden for a transfers-only list until its filter is cleared', async () => {
    api.transactions.getTransferVisibility.mockResolvedValue('hidden')
    const { user } = await renderPage('/transactions?type=transfer')
    await screen.findByText('Transfer out')
    expect(api.transactions.list.mock.calls.at(-1)![0]).toMatchObject({ type: 'transfer', exclude_transfers: undefined })
    await user.click(screen.getByRole('button', { name: /Type.*Transfer/i }))
    await waitFor(() => expect(api.transactions.list).toHaveBeenLastCalledWith(expect.objectContaining({
      type: undefined, exclude_transfers: true,
    })))
    expect(api.transactions.saveTransferVisibility).not.toHaveBeenCalled()
  })
})

describe('collapsed transfer pairs', () => {
  beforeEach(() => {
    api.transactions.getTransferGrouping.mockResolvedValue(true)
    api.transactions.getTransferVisibility.mockResolvedValue('dimmed')
    api.transactions.list.mockResolvedValue({
      items: [
        { ...rows[1], account_id: 'acc-2', amount: 2, currency: 'USD', date: '2026-10-09' },
        rows[0],
        rows[2],
      ],
      total: 3, display_total: 2, pairs: [['tx-in', 'tx-out']], page: 1, limit: 50,
    })
  })

  it.each([false, true])('expands and edits individual legs with mixed selection (mobile: %s)', async (mobile) => {
    viewport.mobile = mobile
    const { user } = await renderPage()
    const summary = await screen.findByRole('button', { name: /Checking → Savings/ })
    expect(summary).toHaveAttribute('aria-expanded', 'false')
    expect(summary).toHaveClass('dimmed-transfer-text')
    expect(summary.closest(mobile ? 'div' : 'tr')).toHaveClass('bg-muted/40')
    expect(summary).toHaveTextContent('BRL')
    expect(summary).toHaveTextContent('USD')
    expect(summary).toHaveTextContent('10/8/2026 → 10/9/2026')
    expect(screen.queryByText('Transfer out')).not.toBeInTheDocument()
    expect(screen.getByText('Transfer plain')).toBeInTheDocument()
    const checkbox = screen.getByRole('checkbox', { name: 'Select transfer from Checking to Savings' })
    await user.click(checkbox)
    expect(checkbox).toBeChecked()
    if (mobile) {
      await user.click(summary)
    } else {
      summary.focus()
      await user.keyboard('{Enter}')
    }
    expect(summary).toHaveAttribute('aria-expanded', 'true')
    const debit = screen.getByRole('checkbox', { name: 'Transfer out' })
    expect(debit).toBeChecked()
    expect(screen.getByRole('checkbox', { name: 'Transfer in' })).toBeChecked()
    await user.click(debit)
    expect(checkbox).toBePartiallyChecked()
    await user.click(screen.getByText('Transfer in'))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
  })

  it('expands the pair containing a linked transaction', async () => {
    await renderPage('/transactions?highlight=tx-out')
    expect(await screen.findByText('Transfer out')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Checking → Savings/ })).toHaveAttribute('aria-expanded', 'true')
  })

  it('saves grouping independently of visibility', async () => {
    const { user } = await renderPage()
    await user.click(await screen.findByRole('switch', { name: 'Collapse linked transfers' }))
    await waitFor(() => expect(api.transactions.saveTransferGrouping).toHaveBeenCalledWith('ws-1', false))
    expect(api.transactions.saveTransferVisibility).not.toHaveBeenCalled()
    expect(api.transactions.list.mock.calls.at(-1)![0].collapse_transfers).toBeUndefined()
  })
})
