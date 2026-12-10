import { cn } from 'cn'

// The sidebar's mark and wordmark, for the sign-in page and the password dialogs.
export function Logo({ className }: { className?: string }) {
  return (
    <div className={cn('flex items-center gap-2', className)}>
      <img src="/marconi-mark.png" alt="" className="size-8 shrink-0 object-contain" />
      <img src="/marconi-wordmark.png" alt="Marconi Lab @MAK" className="h-8 w-auto" />
    </div>
  )
}
