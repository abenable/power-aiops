import { BatteryMediumIcon, PlugZapIcon } from 'lucide-react'
import { Alert, AlertDescription, AlertTitle } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from '@/components/ui/card'
import { Item, ItemActions, ItemContent, ItemDescription, ItemGroup, ItemMedia, ItemTitle } from '@/components/ui/item'
import { Table, TableBody, TableCell, TableFooter, TableHead, TableHeader, TableRow } from '@/components/ui/table'
import type { AgentNode } from '@/components/node-table'

// The agent's GET /power: the power service's /state, or configured false without POWER_URL.
export type PowerState =
  | { configured: false }
  | {
      configured: true
      backend: string
      mains: { up: boolean; for_sec: number; losses: number; volts: number; amps: number }
      battery: { volts: number; amps: number; soc: number; runtime_sec: number | null; source: string }
      load_w: number
      relays: Record<string, boolean>
      next_shedding: { start: string; end: string; source: string } | null
      summary: string
    }

const watts = (mw: number | null | undefined) => (mw == null ? '–' : `${(mw / 1000).toFixed(1)} W`)

function MainsAndBattery({ power }: { power: PowerState | null }) {
  if (!power?.configured) {
    return (
      <Alert>
        <PlugZapIcon />
        <AlertTitle>Mains and battery</AlertTitle>
        <AlertDescription>
          {power
            ? "No power service is set (POWER_URL in the agent's .env), so mains, battery charge and time left are not shown."
            : "Couldn't reach the power service."}
        </AlertDescription>
      </Alert>
    )
  }
  const { mains, battery, next_shedding: notice } = power
  const Icon = mains.up ? PlugZapIcon : BatteryMediumIcon
  return (
    <ItemGroup className="gap-2">
      <Item variant="outline" size="sm">
        <ItemMedia variant="icon">
          <Icon />
        </ItemMedia>
        <ItemContent>
          <ItemTitle>
            {mains.up ? 'On mains' : 'On battery'}
            {power.backend === 'sim' && <Badge variant="outline">Simulated</Badge>}
          </ItemTitle>
          <ItemDescription>{power.summary.charAt(0).toUpperCase() + power.summary.slice(1)}.</ItemDescription>
        </ItemContent>
        <ItemActions>
          <Badge variant={!mains.up && battery.soc < 0.4 ? 'destructive' : 'secondary'} className="tabular-nums">
            {Math.round(battery.soc * 100)}% charge
          </Badge>
        </ItemActions>
      </Item>
      <Item variant="muted" size="sm">
        <ItemContent>
          <ItemDescription className="tabular-nums">
            Supply {mains.volts} V, {mains.amps} A. Battery {battery.volts} V, {battery.amps} A.
            {notice && ` Load shedding from ${notice.start.slice(0, 16).replace('T', ' ')}${notice.source ? ` (${notice.source})` : ''}.`}
          </ItemDescription>
        </ItemContent>
      </Item>
    </ItemGroup>
  )
}

// What the nodes report, then mains and battery from the power service.
export function PowerCard({ nodes, power }: { nodes: Array<AgentNode>; power: PowerState | null }) {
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
        <MainsAndBattery power={power} />
      </CardContent>
    </Card>
  )
}
