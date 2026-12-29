import { createHash } from 'node:crypto'
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { join } from 'node:path'
import type { Plugin } from 'vite'

// 和 src/gamesight/web/system_ops.py 的 _WEBUI_SOURCES / webui_fingerprint 是同一套算法，改一边要改另一边
const SOURCES = ['src', 'public', 'index.html', 'package.json', 'package-lock.json', 'vite.config.ts', 'buildInfo.ts']

function filesOf(root: string, path: string): string[] {
  const full = join(root, path)
  if (!existsSync(full)) return []
  if (!statSync(full).isDirectory()) return [path]
  return readdirSync(full).flatMap((name) => filesOf(root, `${path}/${name}`))
}

export function fingerprint(root: string): string {
  const hash = createHash('sha256')
  for (const path of SOURCES.flatMap((item) => filesOf(root, item)).sort()) {
    // Windows 检出的换行不同，不算改动
    const text = readFileSync(join(root, path)).toString('latin1').replaceAll('\r\n', '\n')
    hash.update(`${path}\0`).update(Buffer.from(text, 'latin1')).update('\0')
  }
  return hash.digest('hex')
}

/** 把源码指纹写进 dist，服务据此判断要不要重新构建；拉代码、拷贝文件会改时间，不能拿时间比。 */
export function buildInfo(): Plugin {
  return {
    name: 'gamesight-build-info',
    apply: 'build',
    generateBundle() {
      this.emitFile({ type: 'asset', fileName: 'build-info.json', source: JSON.stringify({ source: fingerprint(import.meta.dirname) }) })
    },
  }
}
