import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { transactions, type TransferVisibility } from '@/lib/api'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'

function useTransferPreference<T>(
  name: string,
  fallback: T,
  read: (workspace: string) => Promise<T>,
  write: (workspace: string, value: T) => Promise<void>,
) {
  const { t } = useTranslation()
  const { user } = useAuth()
  const { current } = useWorkspace()
  const workspaceId = current?.id ?? ''
  const queryClient = useQueryClient()
  const queryKey = [name, user?.id, workspaceId] as const
  const preference = useQuery({
    queryKey,
    enabled: !!workspaceId && !!user?.id,
    queryFn: () => read(workspaceId),
    retry: 1,
  })
  const save = useMutation({
    mutationFn: ({ key, value }: { key: typeof queryKey; value: T }) => write(key[2], value),
    onMutate: ({ key }) => queryClient.cancelQueries({ queryKey: key }),
    onSuccess: (_, { key, value }) => queryClient.setQueryData(key, value),
    onError: () => toast.error(t('library.saveFailed')),
  })

  // A workspace can change before a save finishes. Only show the pending
  // choice where it was made, and only update that workspace's cache.
  const pending = save.isPending && save.variables.key[1] === user?.id && save.variables.key[2] === workspaceId
  return {
    value: pending ? save.variables.value : preference.data ?? fallback,
    loading: preference.isLoading,
    saving: pending,
    failed: preference.isError && preference.data === undefined,
    retry: preference.refetch,
    save: (value: T) => save.mutate({ key: queryKey, value }),
  }
}

export function useTransferVisibility() {
  const visibility = useTransferPreference<TransferVisibility>(
    'transfer-visibility', 'normal', transactions.getTransferVisibility, transactions.saveTransferVisibility,
  )
  const grouping = useTransferPreference(
    'transfer-grouping', false, transactions.getTransferGrouping, transactions.saveTransferGrouping,
  )
  return {
    ...visibility,
    visibility: visibility.value,
    grouping,
    loading: visibility.loading || grouping.loading,
  }
}
