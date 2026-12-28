import { createContext, useContext, useEffect, useRef, type ReactNode } from 'react'
import { X } from 'lucide-react'

export function Head({ title, copy, children }: { title: string; copy: ReactNode; children?: ReactNode }) {
  return (
    <div className="page-head flex justify-between gap-4 items-center">
      <div>
        <h1>{title}</h1>
        <div className="summary">{copy}</div>
      </div>
      {children}
    </div>
  )
}

export const Feedback = createContext('')
export function Modal({
  title,
  model,
  children,
  close,
  wide = false,
}: {
  title: string
  model?: string
  children: ReactNode
  close: () => void
  wide?: boolean
}) {
  const feedback = useContext(Feedback)
  const el = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const node = el.current!
    node.showModal()
    return () => node.close()
  }, [])
  return (
    <dialog
      ref={el}
      onCancel={(e) => {
        e.preventDefault()
        close()
      }}
      className={wide ? 'wide' : ''}
    >
      <div className="dialog-title">
        <div className="flex items-center flex-wrap gap-x-2">
          <h2>{title}</h2>
          {model && <span className="light">{model}</span>}
        </div>
        <button className="icon" aria-label="关闭" onClick={close}>
          <X size={21} />
        </button>
      </div>
      <div className="dialog-body">
        {feedback && (
          <p className="warnline" role="alert">
            {feedback}
          </p>
        )}
        {children}
      </div>
    </dialog>
  )
}
