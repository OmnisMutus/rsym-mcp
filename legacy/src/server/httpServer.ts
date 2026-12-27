import { randomUUID, timingSafeEqual } from 'node:crypto';
import { createServer, type IncomingMessage, type Server, type ServerResponse } from 'node:http';
import type { RsymEngine } from '../core/engine.js';

export interface RsymHttpServerOptions {
  host?: string;
  port?: number;
  /** Optional shared bearer token (defaults to process.env.RSYM_HTTP_TOKEN if set). */
  authToken?: string;
  /** Maximum JSON-RPC request body size in bytes (default: 1 MiB). */
  maxBodyBytes?: number;
  /** Optional explicit CORS allowlist; wildcard '*' is never emitted when authToken is set. */
  allowedOrigins?: string[];
}

export interface RsymHttpServerHandle {
  server: Server;
  host: string;
  port: number;
  url: string;
  close: () => Promise<void>;
}

const TOOL_DEFINITIONS = [
  {
    name: 'rsym_context',
    description:
      'Retrieve compact, hash-verified symbolic context relevant to a query instead of stuffing full documents into the prompt.',
    inputSchema: {
      type: 'object',
      properties: {
        query: { type: 'string', minLength: 1 },
        max_tokens: { type: 'integer', minimum: 60, maximum: 4000, default: 400 },
        include_constraints: { type: 'boolean', default: true },
        auto_expand_if_under_tokens: { type: 'integer', minimum: 0, maximum: 2000, default: 0 },
      },
      required: ['query'],
    },
  },
  {
    name: 'rsym_expand',
    description:
      'Recover full verbatim canonical evidence, provenance metadata, and live SHA-256 verification for a symbolId, canonicalId, or sourceId.',
    inputSchema: {
      type: 'object',
      properties: {
        ref_id: { type: 'string', minLength: 1 },
      },
      required: ['ref_id'],
    },
  },
  {
    name: 'rsym_store',
    description:
      'Store a canonical record (with PII redaction and durable/volatile tier enforcement) and derive its validated symbolic card.',
    inputSchema: {
      type: 'object',
      properties: {
        title: { type: 'string', minLength: 1 },
        project: { type: 'string', minLength: 1 },
        source_id: { type: 'string', minLength: 1 },
        domain: { type: 'string' },
        tier: { type: 'string', enum: ['durable', 'volatile'] },
        canonical_text: { type: 'string', minLength: 16 },
        observations: { type: 'array', items: { type: 'string' } },
        constraints: { type: 'array', items: { type: 'string' } },
        open_tasks: { type: 'array', items: { type: 'string' } },
      },
      required: ['title', 'project', 'source_id', 'canonical_text'],
    },
  },
  {
    name: 'rsym_update_canonical',
    description:
      'Update canonical text in place without silently rewriting its symbolic card, marking the record STALE_DRIFT until explicit rsym_reindex.',
    inputSchema: {
      type: 'object',
      properties: {
        ref_id: { type: 'string', minLength: 1 },
        canonical_text: { type: 'string', minLength: 16 },
        title: { type: 'string' },
        constraints: { type: 'array', items: { type: 'string' } },
        open_tasks: { type: 'array', items: { type: 'string' } },
      },
      required: ['ref_id', 'canonical_text'],
    },
  },
  {
    name: 'rsym_reindex',
    description:
      'Explicitly re-derive and re-verify a symbolic card from its authoritative canonical record, clearing STALE_DRIFT.',
    inputSchema: {
      type: 'object',
      properties: {
        ref_id: { type: 'string', minLength: 1 },
        observations: { type: 'array', items: { type: 'string' } },
        constraints: { type: 'array', items: { type: 'string' } },
        open_tasks: { type: 'array', items: { type: 'string' } },
      },
      required: ['ref_id'],
    },
  },
];

function constantTimeTokenMatch(provided: string, expected: string): boolean {
  const a = Buffer.from(provided, 'utf8');
  const b = Buffer.from(expected, 'utf8');
  if (a.length !== b.length) return false;
  return timingSafeEqual(a, b);
}

function readJsonBody(req: IncomingMessage, maxBytes: number): Promise<string> {
  return new Promise((resolve, reject) => {
    const chunks: Buffer[] = [];
    let total = 0;
    let aborted = false;

    req.on('data', (chunk: Buffer) => {
      if (aborted) return;
      total += chunk.length;
      if (total > maxBytes) {
        aborted = true;
        req.resume();
        reject(Object.assign(new Error('Payload too large'), { statusCode: 413 }));
        return;
      }
      chunks.push(chunk);
    });

    req.on('end', () => {
      if (!aborted) {
        resolve(Buffer.concat(chunks).toString('utf8'));
      }
    });

    req.on('error', (err: Error) => {
      if (!aborted) reject(err);
    });
  });
}

function sendJson(res: ServerResponse, statusCode: number, body: unknown, extraHeaders?: Record<string, string>): void {
  const payload = JSON.stringify(body);
  res.writeHead(statusCode, {
    'content-type': 'application/json; charset=utf-8',
    'content-length': Buffer.byteLength(payload),
    ...(extraHeaders ?? {}),
  });
  res.end(payload);
}

async function dispatchToolCall(
  engine: RsymEngine,
  toolName: string,
  args: Record<string, unknown>
): Promise<{ isError?: boolean; content: Array<{ type: 'text'; text: string }> }> {
  if (toolName === 'rsym_context') {
    const query = typeof args.query === 'string' ? args.query : '';
    if (!query.trim()) {
      return { isError: true, content: [{ type: 'text', text: 'rsym_context requires a non-empty query string.' }] };
    }
    const result = engine.context({
      query,
      maxTokens: typeof args.max_tokens === 'number' ? args.max_tokens : 400,
      includeConstraints: typeof args.include_constraints === 'boolean' ? args.include_constraints : true,
      autoExpandIfUnderTokens:
        typeof args.auto_expand_if_under_tokens === 'number' ? args.auto_expand_if_under_tokens : 0,
    });
    const metaSummary = {
      matchedCount: result.matchedCount,
      totalRecords: result.totalRecords,
      symbolicTokens: result.symbolicTokens.tokens,
      canonicalTokens: result.canonicalTokens.tokens,
      reductionPct: result.reductionPct,
      constraintRetentionPct: result.constraintRetentionPct,
      staleDriftCount: result.staleDriftCount,
      autoExpandedCount: result.autoExpandedCount,
      symbolRefs: result.symbolRefs.map((r) => ({
        symbolId: r.symbolId,
        sourceId: r.sourceId,
        tier: r.tier,
        autoExpanded: r.autoExpanded,
        status: r.validation.status,
      })),
    };
    return {
      content: [
        {
          type: 'text',
          text: `${result.contextPayload}\n\n# RSYM_META\n${JSON.stringify(metaSummary, null, 2)}`,
        },
      ],
    };
  }

  if (toolName === 'rsym_expand') {
    const refId = typeof args.ref_id === 'string' ? args.ref_id : '';
    const res = engine.expand(refId);
    if (!res.ok) {
      return { isError: true, content: [{ type: 'text', text: res.error }] };
    }
    return {
      content: [
        {
          type: 'text',
          text: [
            `CANONICAL_ID: ${res.canonical.id}`,
            `SYMBOL_ID: ${res.symbolic.symbolId}`,
            `SOURCE: ${res.canonical.sourceId}`,
            `TIER: ${res.canonical.tier}`,
            `SHA256: ${res.canonical.sha256}`,
            `VALIDATION: ${res.validation.status} (${res.validation.notes})`,
            `EXPANDED_TOKENS: ${res.expandedTokens.tokens}`,
            '',
            '--- CANONICAL EVIDENCE ---',
            res.canonical.canonicalText,
          ].join('\n'),
        },
      ],
    };
  }

  if (toolName === 'rsym_store') {
    const res = await engine.store({
      title: String(args.title ?? ''),
      project: String(args.project ?? ''),
      sourceId: String(args.source_id ?? ''),
      domain: typeof args.domain === 'string' ? args.domain : undefined,
      tier: args.tier === 'volatile' || args.tier === 'durable' ? args.tier : undefined,
      canonicalText: String(args.canonical_text ?? ''),
      observations: Array.isArray(args.observations) ? args.observations.map(String) : undefined,
      constraints: Array.isArray(args.constraints) ? args.constraints.map(String) : undefined,
      openTasks: Array.isArray(args.open_tasks) ? args.open_tasks.map(String) : undefined,
    });
    if (!res.ok) {
      return { isError: true, content: [{ type: 'text', text: res.error }] };
    }
    return {
      content: [
        {
          type: 'text',
          text: JSON.stringify(
            {
              status: 'stored',
              canonicalId: res.canonical.id,
              symbolId: res.symbolic.symbolId,
              sourceId: res.canonical.sourceId,
              tier: res.storedInTier,
              sha256: res.canonical.sha256,
              validation: res.validation.status,
              constraintsCount: res.canonical.constraints.length,
              piiRedactions: res.piiRedactions,
            },
            null,
            2
          ),
        },
      ],
    };
  }

  if (toolName === 'rsym_update_canonical') {
    const res = engine.updateCanonical({
      refId: String(args.ref_id ?? ''),
      canonicalText: String(args.canonical_text ?? ''),
      title: typeof args.title === 'string' ? args.title : undefined,
      constraints: Array.isArray(args.constraints) ? args.constraints.map(String) : undefined,
      openTasks: Array.isArray(args.open_tasks) ? args.open_tasks.map(String) : undefined,
    });
    if (!res.ok) {
      return { isError: true, content: [{ type: 'text', text: res.error }] };
    }
    return {
      content: [
        {
          type: 'text',
          text: JSON.stringify(
            {
              status: res.markedStale ? 'updated_stale' : 'updated_unchanged',
              canonicalId: res.canonical.id,
              symbolId: res.symbolic.symbolId,
              sha256: res.canonical.sha256,
              validation: res.validation.status,
              markedStale: res.markedStale,
              piiRedactions: res.piiRedactions,
            },
            null,
            2
          ),
        },
      ],
    };
  }

  if (toolName === 'rsym_reindex') {
    const res = await engine.reindex({
      refId: String(args.ref_id ?? ''),
      observations: Array.isArray(args.observations) ? args.observations.map(String) : undefined,
      constraints: Array.isArray(args.constraints) ? args.constraints.map(String) : undefined,
      openTasks: Array.isArray(args.open_tasks) ? args.open_tasks.map(String) : undefined,
    });
    if (!res.ok) {
      return { isError: true, content: [{ type: 'text', text: res.error }] };
    }
    return {
      content: [
        {
          type: 'text',
          text: JSON.stringify(
            {
              status: 'reindexed',
              canonicalId: res.canonical.id,
              symbolId: res.symbolic.symbolId,
              previousSha256: res.previousSha256,
              newSha256: res.newSha256,
              validation: res.validation.status,
            },
            null,
            2
          ),
        },
      ],
    };
  }

  return {
    isError: true,
    content: [{ type: 'text', text: `Unknown MCP tool "${toolName}".` }],
  };
}

/**
 * Starts a hardened, zero-extra-dependency Streamable HTTP MCP JSON-RPC 2.0 server
 * on `POST /mcp` and a health/integrity endpoint on `GET /health`.
 * Binds strictly to `127.0.0.1` by default.
 */
export async function startRsymHttpServer(
  engine: RsymEngine,
  options: RsymHttpServerOptions = {}
): Promise<RsymHttpServerHandle> {
  const host = options.host ?? '127.0.0.1';
  const port = options.port ?? 3847;
  const authToken = options.authToken ?? process.env.RSYM_HTTP_TOKEN ?? '';
  const maxBodyBytes = Math.max(4096, options.maxBodyBytes ?? 1024 * 1024);
  const allowedOrigins = new Set(options.allowedOrigins ?? []);

  const server = createServer((req: IncomingMessage, res: ServerResponse) => {
    void (async () => {
      const origin = req.headers.origin;
      const corsHeaders: Record<string, string> = {};
      if (origin && allowedOrigins.has(origin)) {
        corsHeaders['access-control-allow-origin'] = origin;
        corsHeaders['vary'] = 'Origin';
      }

      if (req.method === 'OPTIONS') {
        res.writeHead(204, {
          ...corsHeaders,
          'access-control-allow-methods': 'GET, POST, OPTIONS',
          'access-control-allow-headers': 'content-type, authorization, mcp-session-id',
        });
        res.end();
        return;
      }

      const urlPath = (req.url ?? '/').split('?')[0];

      if (req.method === 'GET' && urlPath === '/health') {
        const integrity = engine.checkIntegrity();
        const healthy = integrity.every((r) => r.ok);
        sendJson(
          res,
          healthy ? 200 : 503,
          {
            status: healthy ? 'ok' : 'degraded',
            server: 'rsym-mcp',
            version: '0.2.0',
            transport: 'streamable-http',
            integrity,
          },
          corsHeaders
        );
        return;
      }

      if (urlPath !== '/mcp') {
        sendJson(res, 404, { error: 'Not Found. Use POST /mcp or GET /health.' }, corsHeaders);
        return;
      }

      if (req.method !== 'POST') {
        sendJson(
          res,
          405,
          { error: 'Method Not Allowed. Streamable HTTP MCP requests use POST /mcp.' },
          { ...corsHeaders, allow: 'POST, OPTIONS' }
        );
        return;
      }

      if (authToken) {
        const authHeader = req.headers.authorization ?? '';
        const bearer = authHeader.startsWith('Bearer ') ? authHeader.slice(7).trim() : '';
        if (!bearer || !constantTimeTokenMatch(bearer, authToken)) {
          sendJson(
            res,
            401,
            { jsonrpc: '2.0', id: null, error: { code: -32001, message: 'Unauthorized' } },
            corsHeaders
          );
          return;
        }
      }

      let rawBody: string;
      try {
        rawBody = await readJsonBody(req, maxBodyBytes);
      } catch (err) {
        const status = (err as { statusCode?: number }).statusCode === 413 ? 413 : 400;
        sendJson(
          res,
          status,
          {
            jsonrpc: '2.0',
            id: null,
            error: {
              code: status === 413 ? -32013 : -32700,
              message: status === 413 ? 'Payload too large' : 'Failed to read request body',
            },
          },
          corsHeaders
        );
        return;
      }

      let rpc: { jsonrpc?: unknown; id?: string | number | null; method?: unknown; params?: unknown };
      try {
        rpc = JSON.parse(rawBody) as typeof rpc;
      } catch {
        sendJson(
          res,
          400,
          { jsonrpc: '2.0', id: null, error: { code: -32700, message: 'Parse error: invalid JSON' } },
          corsHeaders
        );
        return;
      }

      if (rpc.jsonrpc !== '2.0' || typeof rpc.method !== 'string') {
        sendJson(
          res,
          400,
          {
            jsonrpc: '2.0',
            id: rpc.id ?? null,
            error: { code: -32600, message: 'Invalid JSON-RPC 2.0 request' },
          },
          corsHeaders
        );
        return;
      }

      const sessionId =
        typeof req.headers['mcp-session-id'] === 'string' && req.headers['mcp-session-id'].trim()
          ? req.headers['mcp-session-id'].trim()
          : randomUUID();
      const sessionHeaders = { ...corsHeaders, 'mcp-session-id': sessionId };

      if (rpc.method === 'notifications/initialized') {
        res.writeHead(202, sessionHeaders);
        res.end();
        return;
      }

      if (rpc.method === 'initialize') {
        sendJson(
          res,
          200,
          {
            jsonrpc: '2.0',
            id: rpc.id ?? null,
            result: {
              protocolVersion: '2025-03-26',
              capabilities: { tools: {} },
              serverInfo: { name: 'rsym-mcp', version: '0.2.0' },
            },
          },
          sessionHeaders
        );
        return;
      }

      if (rpc.method === 'ping') {
        sendJson(res, 200, { jsonrpc: '2.0', id: rpc.id ?? null, result: {} }, sessionHeaders);
        return;
      }

      if (rpc.method === 'tools/list') {
        sendJson(
          res,
          200,
          { jsonrpc: '2.0', id: rpc.id ?? null, result: { tools: TOOL_DEFINITIONS } },
          sessionHeaders
        );
        return;
      }

      if (rpc.method === 'tools/call') {
        const params = (rpc.params && typeof rpc.params === 'object' ? rpc.params : {}) as {
          name?: unknown;
          arguments?: unknown;
        };
        const toolName = typeof params.name === 'string' ? params.name : '';
        const toolArgs =
          params.arguments && typeof params.arguments === 'object'
            ? (params.arguments as Record<string, unknown>)
            : {};

        try {
          const result = await dispatchToolCall(engine, toolName, toolArgs);
          sendJson(res, 200, { jsonrpc: '2.0', id: rpc.id ?? null, result }, sessionHeaders);
        } catch (err) {
          sendJson(
            res,
            500,
            {
              jsonrpc: '2.0',
              id: rpc.id ?? null,
              error: { code: -32603, message: err instanceof Error ? err.message : String(err) },
            },
            sessionHeaders
          );
        }
        return;
      }

      sendJson(
        res,
        404,
        {
          jsonrpc: '2.0',
          id: rpc.id ?? null,
          error: { code: -32601, message: `Method not found: ${rpc.method}` },
        },
        sessionHeaders
      );
    })().catch((err) => {
      if (!res.headersSent) {
        sendJson(res, 500, {
          jsonrpc: '2.0',
          id: null,
          error: { code: -32603, message: err instanceof Error ? err.message : 'Internal Server Error' },
        });
      }
    });
  });

  await new Promise<void>((resolve, reject) => {
    server.once('error', reject);
    server.listen(port, host, () => {
      server.removeListener('error', reject);
      resolve();
    });
  });

  const addr = server.address();
  const boundPort = typeof addr === 'object' && addr ? addr.port : port;
  const url = `http://${host}:${boundPort}/mcp`;

  return {
    server,
    host,
    port: boundPort,
    url,
    close: () =>
      new Promise<void>((resolve, reject) => {
        server.close((err?: Error) => (err ? reject(err) : resolve()));
      }),
  };
}
