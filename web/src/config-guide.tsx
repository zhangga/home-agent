import { useEffect, useState } from 'react'
import {
  AlertTriangle,
  ArrowRight,
  Check,
  Copy,
  ExternalLink,
  Info,
  RefreshCw,
  UsersRound,
} from 'lucide-react'
import { onPhone } from './api'
import { Head } from './layout'
import { householdApi, type OvsaInstance } from './household-api'
import './config-guide.css'

const TOC = [
  ['models', '1', '模型与推理等级'],
  ['homeagent-role', '2', '麦克与本地模型分工'],
  ['soul-vs-members', '3', '角色定位 vs 成员档案'],
  ['faq', '4', '常见问题速查'],
] as const

const SETUP = 'PYTHONPATH=src .venv/bin/python -B -m home_agent.home_mcp_setup'
export const MIKE_SETUP_PREVIEW = `${SETUP} setup-mike --runtime codex --model "模型ID" --dry-run`
const COMMANDS = [
  { cmd: MIKE_SETUP_PREVIEW, desc: '新建或切换示例。请按需替换 codex，并填入该运行时可用的模型 ID。' },
  { cmd: `${SETUP} setup-mike --dry-run`, desc: '已有麦克可预览沿用的运行时和模型' },
  { cmd: `${SETUP} mount homeagent --dry-run`, desc: '预览麦克的 home-mcp 挂载位置' },
  { cmd: 'ovsa restart homeagent --wait', desc: '更新配置或挂载工具后重启麦克' },
  { cmd: 'ovsa status', desc: '核对实例是否就绪和模型是否生效' },
] as const

function needsAgyPrefix(inst: OvsaInstance): boolean {
  const runtime = (inst.runtime || '').trim().toLowerCase()
  const model = (inst.model || '').trim()
  return (
    inst.runtimeSource !== 'live' &&
    runtime === 'agy' &&
    Boolean(model) &&
    model.toLowerCase() !== runtime &&
    !model.includes(':')
  )
}

export function ConfigGuide() {
  const [instances, setInstances] = useState<OvsaInstance[] | null>(null)
  const [loadingInst, setLoadingInst] = useState(!onPhone)
  const [instError, setInstError] = useState('')
  const [copied, setCopied] = useState('')

  async function loadInstances() {
    if (onPhone) return
    setLoadingInst(true)
    setInstError('')
    try {
      const snap = await householdApi.snapshot()
      setInstances(snap.instances)
    } catch (err) {
      setInstError(err instanceof Error ? err.message : '暂时无法读取本机 ovsa 实例信息。')
    } finally {
      setLoadingInst(false)
    }
  }

  useEffect(() => {
    void loadInstances()
  }, [])

  function jump(id: string) {
    document.getElementById(id)?.scrollIntoView({ behavior: 'smooth', block: 'start' })
  }

  async function copyCommand(cmd: string) {
    try {
      await navigator.clipboard.writeText(cmd)
      setCopied(cmd)
      window.setTimeout(() => setCopied((cur) => (cur === cmd ? '' : cur)), 1800)
    } catch {
      // Clipboard may be unavailable in restricted contexts; ignore silently.
    }
  }

  return (
    <>
      <Head
        title="配置与使用说明"
        copy="模型与推理等级在哪改、麦克和本地语音服务的职责分工、角色定位与家庭成员档案填写指南"
      >
        <div className="hh-head-actions">
          {!onPhone && (
            <a
              className="btn secondary small"
              href="http://127.0.0.1:3737"
              target="_blank"
              rel="noreferrer"
            >
              SuperAgent 控制台 <ExternalLink size={14} />
            </a>
          )}
          {!onPhone && (
            <a className="btn primary small" href="#members">
              <UsersRound size={15} />成员与实例
            </a>
          )}
        </div>
      </Head>

      <div className="cg-toc" role="navigation" aria-label="说明目录">
        {TOC.map(([id, num, label]) => (
          <button key={id} type="button" className="cg-toc-btn" onClick={() => jump(id)}>
            <span className="cg-toc-num">{num}</span>
            {label}
          </button>
        ))}
      </div>

      <div className="cg-stack">
        {/* 1. Models & Reasoning Effort */}
        <section id="models" className="card panel cg-section" aria-labelledby="cg-h-models">
          <div className="cg-section-head">
            <div className="cg-section-title">
              <span className="cg-step-badge">1</span>
              <div>
                <h2 id="cg-h-models">每个 SuperAgent 的模型和推理等级在哪设置？</h2>
                <p className="cg-lead">先选运行时（Runtime），再从该运行时的可用模型中选择。</p>
              </div>
            </div>
          </div>

          <div className="cg-grid-3">
            <div className="cg-subcard">
              <div className="cg-subcard-top">
                <h3>SuperAgent 控制台</h3>
                <span className="hh-tag ok">图形界面</span>
              </div>
              <p>
                打开 <code>http://127.0.0.1:3737</code> → 选中对应实例 → <strong>「实例设置」</strong> →
                在 <strong>「Router 设置」</strong> 调整运行时、主模型和推理档位。下方可单独设置 <strong>Worker</strong>。
              </p>
              <p>
                未启用 API Key 时，本地网页默认只读。若已启用，在本机运行 <code>ovsa console auth --show</code> 可查看登录密钥。
              </p>
            </div>

            <div className="cg-subcard">
              <div className="cg-subcard-top">
                <h3>微信私聊命令</h3>
                <span className="hh-tag">个人实例</span>
              </div>
              <ul className="cg-bullets">
                <li><code>/status</code> 查看实际运行时、模型与档位</li>
                <li><code>/runtime &lt;运行时&gt;</code> 切换运行时</li>
                <li><code>/model &lt;模型ID&gt;</code> 更换当前运行时的模型</li>
                <li><code>/effort &lt;档位&gt;</code> 调整支持独立设置的推理档位</li>
                <li><code>/worker</code> 配置后台 Worker</li>
              </ul>
            </div>

            <div className="cg-subcard">
              <div className="cg-subcard-top">
                <h3>修改 config.json</h3>
                <span className="hh-tag quiet">固定默认值</span>
              </div>
              <p>
                在 <code>~/.ov-superagent/config.json</code> 找到目标实例。用 <code>primaryRuntime</code> 指定运行时，
                建议将 <code>model</code> 写成 <code>&lt;运行时&gt;:&lt;模型ID&gt;</code>，确保前缀与运行时一致。
              </p>
              <p>保存后运行 <code>ovsa restart &lt;实例名&gt; --wait</code>。切换运行时后，还需为新运行时挂载家庭工具。</p>
            </div>
          </div>

          <div className="cg-callout info" role="note" aria-label="注册与更新麦克">
            <Info size={19} style={{ marginTop: 2 }} />
            <div className="cg-callout-body">
              <strong>注册、更新麦克或挂载家庭工具</strong>
              <ul>
                <li>
                  <strong>首次注册</strong>时，<code>setup-mike</code> 必须指定 <code>--runtime codex</code> 或 <code>--runtime agy</code>，
                  并用 <code>--model</code> 提供该运行时的模型 ID。脚本会写入模型前缀并挂载 <code>home-mcp</code>。
                </li>
                <li>
                  <strong>更新已有麦克</strong>时，省略 <code>--runtime</code> 和 <code>--model</code> 会优先沿用麦克当前使用的运行时和模型，离线时沿用配置文件中的值。
                  切换运行时要同时指定新模型。
                </li>
                <li>
                  <strong>只挂载工具</strong>时用 <code>mount &lt;实例名&gt;</code>，不会切换运行时或模型。
                  找不到实例或无法判断运行时时，请显式指定 <code>--runtime</code>。
                </li>
              </ul>
              <p>在仓库根目录运行下方命令。带 <code>--dry-run</code> 只预览，确认后去掉该参数再执行。新建后用 <code>ovsa start homeagent</code> 启动麦克。</p>
            </div>
          </div>

          <details className="mt-3 text-sm">
            <summary className="cursor-pointer">如果使用 agy（Antigravity）</summary>
            <p className="mt-2">
              运行 <code>agy models</code> 查看可用 ID。推理档位是模型 ID 的一部分，保留 <code>-low</code>、<code>-medium</code> 等后缀。
              手改配置文件时，模型前缀使用 <code>agy:</code>。
            </p>
          </details>

          <div className="cg-cmd-list" aria-label="常用终端命令">
            {COMMANDS.map(({ cmd, desc }) => (
              <div className="cg-cmd-row" key={cmd}>
                <div className="cg-cmd-main">
                  <span className="cg-cmd-code">{cmd}</span>
                  <span className="cg-cmd-desc">{desc}</span>
                </div>
                <button
                  type="button"
                  className={'cg-copy-btn' + (copied === cmd ? ' done' : '')}
                  onClick={() => void copyCommand(cmd)}
                  aria-label={'复制命令 ' + cmd}
                >
                  {copied === cmd ? <Check size={13} /> : <Copy size={13} />}
                  {copied === cmd ? '已复制' : '复制'}
                </button>
              </div>
            ))}
          </div>

          {!onPhone && (
            <div className="cg-live-box" aria-label="本机当前实例模型速览">
              <div className="cg-live-head">
                <strong>本机当前 SuperAgent 实例模型速览</strong>
                <button
                  type="button"
                  className="btn secondary small"
                  disabled={loadingInst}
                  onClick={() => void loadInstances()}
                >
                  <RefreshCw size={13} />刷新
                </button>
              </div>
              {instError ? (
                <p className="warnline">{instError}</p>
              ) : loadingInst && !instances ? (
                <p>正在读取本机 ovsa 实例…</p>
              ) : !instances?.length ? (
                <p>未检测到本机 ovsa 实例配置。</p>
              ) : (
                <div className="cg-live-grid">
                  {instances.map((inst) => {
                    const missingPrefix = needsAgyPrefix(inst)
                    return (
                      <div className="cg-inst-pill" key={inst.id}>
                        <div className="cg-inst-top">
                          <strong>{inst.displayName}</strong>
                          <span className={'hh-tag ' + (missingPrefix ? 'warn' : 'ok')}>
                            {missingPrefix ? '缺少 agy: 前缀' : inst.channel || 'standard'}
                          </span>
                        </div>
                        <div className="cg-inst-meta">
                          <span>ID：{inst.id}</span>
                          <span>Runtime：{inst.runtime || '未知'}</span>
                          {inst.runtimeSource === 'config' && <span>仅显示配置值</span>}
                        </div>
                        <div className="cg-inst-meta">
                          <span>模型：<code>{inst.model || (inst.runtimeSource ? '未知' : '默认模型')}</code></span>
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}
            </div>
          )}
        </section>

        {/* 2. homeagent Model & Responsibilities */}
        <section id="homeagent-role" className="card panel cg-section" aria-labelledby="cg-h-homeagent">
          <div className="cg-section-head">
            <div className="cg-section-title">
              <span className="cg-step-badge">2</span>
              <div>
                <h2 id="cg-h-homeagent">homeagent 本身需要配置模型吗？主要处理什么事？</h2>
                <p className="cg-lead">把「标准 SuperAgent 实例麦克」与「本机语音服务」两层分开看最清楚。</p>
              </div>
            </div>
          </div>

          <div className="cg-grid-2">
            <div className="cg-subcard highlight">
              <div className="cg-subcard-top">
                <h3>客厅麦克实例（homeagent · ovsa）</h3>
                <span className="hh-tag ok">需要配问答大模型</span>
              </div>
              <p>
                麦克为全家提供语音问答，无需每人开通微信实例。选模型时优先考虑回答速度和家庭工具调用的准确性。
              </p>
              <ul className="cg-bullets">
                <li><strong>读写家庭事实</strong>：调用 <code>home-mcp</code> 查/记物品位置、买菜清单、日程与周期提醒、访客模式</li>
                <li><strong>家庭传话与联动</strong>：处理“告诉妈妈……”（5 秒可取消后推微信）以及长清单“发我微信”</li>
                <li><strong>家庭长期软记忆</strong>：在麦克的 OpenViking 家庭空间沉淀家庭偏好、习惯与背景</li>
                <li><strong>通用扩展能力</strong>：天气、联网搜索、后续智能家居 Skill / MCP，不改语音代码</li>
                <li><strong>口语节奏控制</strong>：1–3 句简洁口语回答，慢操作前先发 <code>interim</code> 口头过渡语</li>
              </ul>
            </div>

            <div className="cg-subcard">
              <div className="cg-subcard-top">
                <h3>本机语音服务（home-agent · 管理页）</h3>
                <span className="hh-tag quiet">不配问答大模型</span>
              </div>
              <p>
                本机负责收音、识别、播报和本地快指令。免唤醒自动收录默认关闭，开启后每批整理前会核对麦克当前使用的运行时和模型。
              </p>
              <ul className="cg-bullets">
                <li><strong>本地快指令</strong>包括调节音量、复述上一条回答、随时喊停、5 秒内取消传话、报时与倒计时。唤醒后可在 12 秒内连续追问。</li>
                <li>
                  <strong>ASR 本地转写模型</strong>：<code>Qwen3-ASR</code> / <code>Paraformer</code>（带家庭热词）
                  {' · '}<a className="footer-link" href="#speech">去语音识别</a>
                </li>
                <li>
                  <strong>声纹识别模型</strong>：<code>ERes2NetV2</code>，给说话人贴个性化标签（认不出也照常答）
                  {' · '}<a className="footer-link" href="#family">去声纹设置</a>
                </li>
                <li>
                  <strong>TTS 本地合成模型</strong>：<code>Kokoro-82M</code> 或 Mac 系统语音，按句流水线出声
                  {!onPhone && <>{' · '}<a className="footer-link" href="#qa-model">去语音与播报</a></>}
                </li>
              </ul>
            </div>
          </div>

          <div className="cg-callout info" role="note">
            <Info size={18} style={{ marginTop: 2 }} />
            <div className="cg-callout-body">
              <strong>和个人微信实例的分工</strong>
              <p>
                个人微信实例只服务于<strong>本人微信私聊与个人记忆</strong>，不会把普通私聊灌入家庭库；仅当你自然提到“帮全家记下……”或“告诉爸爸……”时，通过同一套{' '}
                <code>home-mcp</code> 读写家庭共享库或发传话。
              </p>
            </div>
          </div>
        </section>

        {/* 3. Soul vs Household Members */}
        <section id="soul-vs-members" className="card panel cg-section" aria-labelledby="cg-h-soul">
          <div className="cg-section-head">
            <div className="cg-section-title">
              <span className="cg-step-badge">3</span>
              <div>
                <h2 id="cg-h-soul">SuperAgent「角色定位」vs 家庭成员档案：各有什么用？</h2>
                <p className="cg-lead">一个是给 AI 看的人设与风格规范，一个是给程序查表的全家通讯录与路由表。</p>
              </div>
            </div>
            {!onPhone && (
              <a className="btn secondary small" href="#members">
                去编辑成员档案 <ArrowRight size={14} />
              </a>
            )}
          </div>

          <div className="cg-diff-banner">
            <div className="cg-diff-item">
              <strong>SuperAgent 角色定位（Soul）</strong>
              <p>决定「AI 助手自己是谁、怎么说话、怎么做事」——每个实例独立一份，注入大模型系统提示词。</p>
            </div>
            <div className="cg-diff-item">
              <strong>home-agent 家庭成员档案</strong>
              <p>决定「家里有哪些人、平时怎么叫、声纹与微信各自对应谁」——全家共用一份，给代码路由与工具查询。</p>
            </div>
          </div>

          <div className="cg-table-wrap mb-4">
            <table className="cg-table">
              <thead>
                <tr>
                  <th>对比项</th>
                  <th>SuperAgent 角色定位（Soul）</th>
                  <th>home-agent 家庭成员档案</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>存放位置</td>
                  <td><code>~/.ov-superagent/souls/&lt;实例id&gt;.md</code></td>
                  <td><code>~/.home-agent/household.db</code>（管理页「家庭记忆 → 成员与实例」）</td>
                </tr>
                <tr>
                  <td>使用对象</td>
                  <td><strong>大模型</strong>（作为系统提示词阅读）</td>
                  <td><strong>语音代码与 home-mcp</strong>（声纹映射、称呼解析、微信投递路由）</td>
                </tr>
                <tr>
                  <td>共享方式</td>
                  <td>每个 SuperAgent 实例各自一份</td>
                  <td>全家唯一一份，麦克与所有挂载 <code>home-mcp</code> 的微信实例实时共享</td>
                </tr>
                <tr>
                  <td>修改生效</td>
                  <td>微信发 <code>/new</code> 或重启对应实例</td>
                  <td>保存即刻生效</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div className="cg-grid-2 mb-4">
            <div className="cg-subcard">
              <div className="cg-subcard-top">
                <h3>Soul（角色定位）建议填什么</h3>
                <span className="hh-tag ok">写进 Soul</span>
              </div>
              <ul className="cg-bullets">
                <li><strong>身份与职责</strong>：如客厅全家助手「麦克」或某成员专属个人助手</li>
                <li><strong>语气与篇幅</strong>：简短口语、1–3 句结论先行、不念 Markdown、对儿童温和有趣</li>
                <li><strong>交互习惯与底线</strong>：慢查询先口头过渡、群聊默认静默降噪、敏感操作先确认</li>
              </ul>
            </div>
            <div className="cg-subcard">
              <div className="cg-subcard-top">
                <h3>Soul 里不需要填什么</h3>
                <span className="hh-tag quiet">放到别处更合适</span>
              </div>
              <ul className="cg-bullets">
                <li><strong>动态家庭事实</strong>：物品位置、买菜清单、日程提醒（统一走 <code>home-mcp</code>）</li>
                <li><strong>成员路由信息</strong>：声纹槽位、微信实例 ID（统一填在家庭成员档案）</li>
                <li><strong>家庭工具规则</strong>随 <code>home-mcp</code> 一起挂载。Codex 使用工作区的 <code>AGENTS.md</code>，agy 使用 <code>.agents/rules/home-agent.md</code>。</li>
              </ul>
            </div>
          </div>

          <h3 className="mb-2" style={{ fontSize: 16 }}>家庭成员档案逐字段填写指南</h3>
          <div className="cg-table-wrap">
            <table className="cg-table">
              <thead>
                <tr>
                  <th>字段</th>
                  <th>建议</th>
                  <th>实际作用（程序如何用它）</th>
                  <th>填写示例</th>
                </tr>
              </thead>
              <tbody>
                <tr>
                  <td>成员 ID</td>
                  <td><span className="hh-tag">必填</span></td>
                  <td>数据库稳定主键，日程、清单、传话内部引用</td>
                  <td><code>dad</code> / <code>mom</code> / <code>kid</code>（简短固定）</td>
                </tr>
                <tr>
                  <td>姓名</td>
                  <td><span className="hh-tag">必填</span></td>
                  <td>客厅播报称呼、微信传话抬头与列表显示</td>
                  <td>家人常用姓名或称呼</td>
                </tr>
                <tr>
                  <td>角色</td>
                  <td><span className="hh-tag">必填</span></td>
                  <td>识别到 <code>child</code>（儿童）时麦克自动切换温和适龄语气</td>
                  <td>家长 / 成人 / 儿童</td>
                </tr>
                <tr>
                  <td>常用称呼</td>
                  <td><span className="hh-tag ok">推荐填全</span></td>
                  <td>“告诉妈妈”“提醒宝宝”靠姓名和别名精确命中</td>
                  <td><code>妈妈,老婆</code>（可加入语音转写常见同音字）</td>
                </tr>
                <tr>
                  <td>关联个人实例</td>
                  <td><span className="hh-tag quiet">按需选填</span></td>
                  <td>传话、提醒和“发我微信”按此推对方微信；留空则走客厅播报兜底</td>
                  <td>有微信实例选对应项；儿童/老人选「不关联」</td>
                </tr>
                <tr>
                  <td>声纹槽位</td>
                  <td><span className="hh-tag quiet">可选</span></td>
                  <td>把声纹 <code>A/B/C/D</code> 翻译成真实姓名与角色；不录也可正常提问</td>
                  <td>与「声纹设置」页的槽位一一对应</td>
                </tr>
                <tr>
                  <td>备注</td>
                  <td><span className="hh-tag quiet">可选</span></td>
                  <td>模型查成员列表时一并参考的简短长期信息</td>
                  <td><code>6岁</code>、<code>一年级</code>、忌口/过敏史</td>
                </tr>
              </tbody>
            </table>
          </div>

          <div className="cg-callout" role="note">
            <AlertTriangle size={18} style={{ marginTop: 2 }} />
            <div className="cg-callout-body">
              <strong>填写与维护提醒</strong>
              <ul>
                <li>如果重命名了某个 SuperAgent 微信实例的 ID，记得回到 <strong>「家庭记忆 → 成员与实例」</strong> 更新对应成员的「关联个人实例」，否则微信推送会找不到目录。</li>
                <li>孩子或老人不需要单独创建微信实例，留空即可正常使用客厅音箱并接收客厅播报兜底（22:00–07:00 免打扰）。</li>
              </ul>
            </div>
          </div>
        </section>

        {/* 4. FAQ */}
        <section id="faq" className="card panel cg-section" aria-labelledby="cg-h-faq">
          <div className="cg-section-head">
            <div className="cg-section-title">
              <span className="cg-step-badge">4</span>
              <div>
                <h2 id="cg-h-faq">常见问题速查</h2>
                <p className="cg-lead">日常改配置时最容易踩的 4 个小坑。</p>
              </div>
            </div>
          </div>

          <div className="cg-faq-list">
            <div className="cg-faq">
              <h3>改了 config.json 的模型，但感觉没生效？</h3>
              <p>
                在目标运行时核对模型 ID。若 <code>model</code> 带前缀，请检查它是否与 <code>primaryRuntime</code> 一致。
                执行 <code>ovsa restart &lt;实例名&gt; --wait</code> 后，用 <code>ovsa status</code> 确认实例已就绪。
                麦克的实际运行时和模型可在「语音与播报」查看。标有「配置值」时，仍未确认实时状态。
              </p>
            </div>
            <div className="cg-faq">
              <h3>客厅传话提示“未送达”或转成客厅播报了？</h3>
              <p>
                依次检查：① 成员档案的「关联个人实例」是否正确；② 对方微信实例在 <code>ovsa status</code> 里是否就绪；③ 扫码绑定后本人是否给微信 Bot 主动发过首条消息。
              </p>
            </div>
            <div className="cg-faq">
              <h3>改了角色定位（Soul），助手语气怎么没变？</h3>
              <p>
                Soul 在实例启动、新会话或切换 Runtime 时加载。微信私聊发一条 <code>/new</code>，或运行{' '}
                <code>ovsa restart &lt;实例名&gt; --wait</code> 即可应用新设定。
              </p>
            </div>
            <div className="cg-faq">
              <h3>客厅叫“麦克”没反应，或一直提示等待连接？</h3>
              <p>
                检查 <code>ovsa status</code> 中 <code>superagent-homeagent</code> 是否运行中，以及管理页「语音与播报」里的「常驻唤醒」是否开启。
              </p>
            </div>
          </div>
        </section>

        <div className="cg-doc-foot">
          <span>完整 Markdown 文档已同步保存在仓库 <code>docs/config-guide.md</code>，换机或离线查阅时可直接打开。</span>
          {!onPhone && (
            <a className="footer-link" href="#qa-model">返回语音与播报 →</a>
          )}
        </div>
      </div>
    </>
  )
}
