'use client'

import * as React from 'react'

// whether the floating AI chat button is shown; kept per browser
const KEY = 'openuba.aiAssistant.enabled'
const EVENT = 'openuba:ai-assistant'

function read(): boolean {
  if (typeof window === 'undefined') return true
  return window.localStorage.getItem(KEY) !== 'false'
}

export function useAiAssistantEnabled(): [boolean, (value: boolean) => void] {
  const [enabled, setEnabled] = React.useState(true)

  React.useEffect(() => {
    setEnabled(read())
    const sync = () => setEnabled(read())
    window.addEventListener(EVENT, sync)
    window.addEventListener('storage', sync)
    return () => {
      window.removeEventListener(EVENT, sync)
      window.removeEventListener('storage', sync)
    }
  }, [])

  const update = React.useCallback((value: boolean) => {
    window.localStorage.setItem(KEY, String(value))
    window.dispatchEvent(new Event(EVENT))
  }, [])

  return [enabled, update]
}
