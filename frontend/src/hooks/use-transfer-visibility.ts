import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { useTranslation } from 'react-i18next'
import { toast } from 'sonner'

import { transactions, type TransferVisibility } from '@/lib/api'
import { useAuth } from '@/contexts/auth-context'
import { useWorkspace } from '@/contexts/workspace-context'

export function useTransferVisibility() {
  const { t } = useTranslation()
  const { user } = useAuth()
  const { current } = useWorkspace()
  const workspaceId = current?.id ?? ''
  const queryClient = useQueryClient()
  const queryKey = ['transfer-visibility', user?.id, workspaceId] as const
  const preference = useQuery({
    queryKey,
    enabled: !!workspaceId && !!user?.id,
    queryFn: () => transactions.getTransferVisibility(workspaceId),
    retry: 1,
  })
  const save = useMutation({
    mutationFn: ({ key, visibility }: { key: typeof queryKey; visibility: TransferVisibility }) =>
      transactions.saveTransferVisibility(key[2], visibility),
    onMutate: ({ key }) => queryClient.cancelQueries({ queryKey: key }),
    onSuccess: (_, { key, visibility }) => queryClient.setQueryData(key, visibility),
    onError: () => toast.error(t('library.saveFailed')),
  })

  // A workspace can change before a save finishes. Only show the pending
  // choice where it was made, and only update that workspace's cache.
  const pending = save.isPending && save.variables.key[1] === user?.id && save.variables.key[2] === workspaceId
  return {
    visibility: pending ? save.variables.visibility : preference.data ?? 'normal',
    loading: preference.isLoading,
    saving: pending,
    failed: preference.isError && !preference.data,
    retry: preference.refetch,
    save: (visibility: TransferVisibility) => save.mutate({ key: queryKey, visibility }),
  }
}
