export type Instance = {
  id: string
  name: string
  runtime: string
  supported: boolean
  authorized: boolean
  mounted: boolean
  connected: boolean
  blocked: boolean
  cleanup: boolean
  restriction?: string
  climateEligible?: boolean
  climateAuthorized?: boolean
}
export type Plugin<T> = {
  id: string
  name: string
  enabled: boolean
  settings: T
  instances: Instance[]
}
export type Params = Record<string, string | number | boolean | string[]>

export async function request(action: string, params: Params = {}, target = 'home_assistant') {
  const res = await fetch(action ? '/api/plugins/' + target + '/' + action : '/api/plugins', {
    method: action ? 'POST' : 'GET', cache: 'no-store', redirect: 'error',
    headers: action ? { 'Content-Type': 'application/json' } : undefined,
    body: action ? JSON.stringify(params) : undefined,
    signal: AbortSignal.timeout(action === 'start' ? 300000 : 120000),
  })
  const result = await res.json()
  if (!res.ok) throw new Error(result.error || '请求未完成，请刷新后重试。')
  return action ? result : Object.fromEntries(result.map((p: Plugin<unknown>) => [p.id, p]))
}

type AccessProps = {
  instances: Instance[]
  busy: boolean
  allowGrant: boolean
  grant: (i: Instance) => void
  revoke: (i: Instance) => void
}

export function InstanceGrants({ instances, busy, allowGrant, grant, revoke }: AccessProps) {
  return <>
    {!instances.length && <p>尚未找到可配置的标准助手实例。</p>}
    {instances.map(i => <div className="ha-instance" role="group" aria-label={i.name} key={i.id}>
      <div><strong>{i.name}</strong><small>{i.runtime || '未知运行时'} · {
        i.cleanup ? '已撤权，配置待清理' : i.restriction ? i.restriction : !i.authorized ? (i.supported ? '未授权' : '需要独立工作区和受支持的运行时')
          : !i.mounted ? '挂载失效，请撤权后重试' : i.blocked ? '访客模式或状态未知，禁止查询'
            : i.connected ? '工具已连接' : '已写入挂载配置，工具未连接'
      }</small></div>
      {i.authorized || i.cleanup
        ? <button className="btn secondary small" disabled={busy} onClick={() => revoke(i)}>{i.cleanup ? '重试清理' : '撤销授权'}</button>
        : <button className="btn secondary small" disabled={busy || !i.supported || !allowGrant}
          onClick={() => grant(i)}>授权</button>}
    </div>)}
  </>
}
