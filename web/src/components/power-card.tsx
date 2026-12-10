import { PlugZapIcon } from 'lucide-react'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { AgentNode } from '@/components/node-table'

const watts = (mw: number | null | undefined) => (mw == null ? '–' : `${(mw / 1000).toFixed(1)} W`)

// Only what the nodes report. Mains and battery have no sensors yet, so they are named, not guessed.
export function PowerCard({ nodes }: { nodes: Array<AgentNode> }) {
  const metered = nodes.filter((n) => n.power_mw != null)
  const rows = nodes.filter((n) => n.power_mw != null || n.undervoltage || n.throttled)
  const total = metered.reduce((sum, n) => sum + (n.power_mw ?? 0), 0)
  return (
    <Card>
      <CardHeader>
        <CardTitle>Power</CardTitle>
        <CardDescription>Measured draw, and undervoltage or throttling, from the nodes that report it.</CardDescription>
      </CardHeader>
      <CardContent className="flex flex-col gap-4">
        {rows.length ? (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead scope="col">Node</TableHead>
                <TableHead scope="col">Health</TableHead>
                <TableHead scope="col" className="text-right">Draw</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((n) => (
                <TableRow key={n.name}>
                  <TableCell className="font-mono">{n.name}</TableCell>
                  <TableCell>
                    <span className="flex flex-wrap gap-1.5">
                      {n.undervoltage ? <Badge variant="destructive">Undervoltage</Badge> : null}
                      {n.throttled ? <Badge variant="destructive">Throttled</Badge> : null}
                      {n.undervoltage === 0 && n.throttled === 0 && <Badge variant="secondary">OK</Badge>}
                      {n.undervoltage == null && n.throttled == null && '–'}
                    </span>
                  </TableCell>
                  <TableCell className="text-right tabular-nums">{watts(n.power_mw)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
            {metered.length > 0 && (
              <TableFooter>
                <TableRow>
                  <TableCell colSpan={2}>Total{metered.length < nodes.length && ` (${metered.length} of ${nodes.length} nodes)`}</TableCell>
                  <TableCell className="text-right tabular-nums">{watts(total)}</TableCell>
                </TableRow>
              </TableFooter>
            )}
          </Table>
        ) : (
          <p className="text-sm text-muted-foreground">
            {nodes.length ? 'No node reports its power draw, undervoltage or throttling.' : 'No node reports its power draw yet.'}
          </p>
        )}
        <Alert>
          <PlugZapIcon />
          <AlertTitle>Mains and battery</AlertTitle>
          <AlertDescription>
            Mains status, battery charge and time left on battery will appear here once the power sensors are connected.
          </AlertDescription>
        </Alert>
      </CardContent>
    </Card>
  )
}
