import { toast } from "sonner"

export interface ToastOptions {
  /** One follow-up action on the toast ("View logs"). */
  action?: { label: string; onClick: () => void }
}

const useCustomToast = () => {
  const showSuccessToast = (description: string, options?: ToastOptions) => {
    toast.success("Success!", {
      description,
      ...(options?.action ? { action: options.action } : {}),
    })
  }

  const showErrorToast = (description: string) => {
    toast.error("Something went wrong!", {
      description,
    })
  }

  return { showSuccessToast, showErrorToast }
}

export default useCustomToast
