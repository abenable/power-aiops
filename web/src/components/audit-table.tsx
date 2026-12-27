import { Link } from '@tanstack/react-router'
import { FileTextIcon } from 'lucide-react'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip'
import { formatDate } from '@/lib/format'
import type { AuditEntry } from '@/lib/policy'
import { CONTROL_EVENTS, MODE_INFO } from '@/lib/policy'

const BAD = new Set(['refused', 'failed', 'rejected', 'ended', 'split', 'no_effect', 'undo_failed'])

// Newest first, as listAudit returns them. `thread` hides the transcript link (on the transcript itself).
export function AuditTable({ entries, thread = true }: { entries: Array<AuditEntry>; thread?: boolean }) {
  return (
    <Table>
      <caption className="sr-only">Actions the agent asked for, took or was refused</caption>
      <TableHeader>
        <TableRow>
          <TableHead scope="col">Time (UTC)</TableHead>
          <TableHead scope="col">Event</TableHead>
          <TableHead scope="col">Action</TableHead>
          <TableHead scope="col">Target</TableHead>
          <TableHead scope="col">Mode</TableHead>
          <TableHead scope="col">Detail</TableHead>
          {thread && <TableHead scope="col" />}
        </TableRow>
      </TableHeader>
      <TableBody>
        {entries.map((e) => (
          <TableRow key={`${e.thread_id}/${e.call_id}/${e.event}`}>
            <TableCell className="whitespace-nowrap text-muted-foreground tabular-nums">{formatDate(e.at)}</TableCell>
            <TableCell>
              <Badge variant={BAD.has(e.event) ? 'destructive' : e.event === 'asked' ? 'outline' : 'secondary'}>{e.event.replace('_', ' ')}</Badge>
            </TableCell>
            <TableCell className="font-mono">{e.action}</TableCell>
            <TableCell className="font-mono">{e.target || '–'}</TableCell>
            <TableCell className="min-w-24 whitespace-normal">{e.mode ? MODE_INFO[e.mode].label : '–'}</TableCell>
            <TableCell className="max-w-64 text-muted-foreground">
              {e.detail ? (
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span tabIndex={0} className="block truncate">
                      {e.detail}
                    </span>
                  </TooltipTrigger>
                  <TooltipContent className="max-w-md break-words whitespace-pre-wrap">{e.detail}</TooltipContent>
                </Tooltip>
              ) : (
                '–'
              )}
            </TableCell>
            {thread && CONTROL_EVENTS.has(e.event) && <TableCell />}
            {thread && !CONTROL_EVENTS.has(e.event) && (
              <TableCell className="text-right">
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button asChild variant="ghost" size="icon-sm">
                      <Link to="/transcripts/$threadId" params={{ threadId: e.thread_id }} aria-label="Transcript">
                        <FileTextIcon />
                      </Link>
                    </Button>
                  </TooltipTrigger>
                  <TooltipContent>Transcript</TooltipContent>
                </Tooltip>
              </TableCell>
            )}
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}
