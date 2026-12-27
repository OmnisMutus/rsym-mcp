import { McpServer } from '@modelcontextprotocol/sdk/server/mcp.js';
import { z } from 'zod';
import type { RsymEngine } from '../core/engine.js';

/**
 * Registers the five model-independent RSYM progressive-disclosure tools
 * on a standard Model Context Protocol (MCP) server:
 *   1. rsym_context  (extract & compress task-relevant symbolic context)
 *   2. rsym_expand   (recover verbatim canonical record + SHA-256 verification)
 *   3. rsym_store    (persist canonical record + derive validated symbolic card)
 *   4. rsym_update_canonical (mutate canonical text; card marked STALE_DRIFT)
 *   5. rsym_reindex  (re-derive + re-verify the symbolic card, clearing STALE_DRIFT)
 */
export function createRsymMcpServer(engine: RsymEngine): McpServer {
  const server = new McpServer({
    name: 'rsym-mcp',
    version: '0.1.0',
  });

  server.registerTool(
    'rsym_context',
    {
      title: 'RSYM Context (Progressive Disclosure)',
      description:
        'Retrieve compact, hash-verified symbolic context relevant to a question instead of stuffing full history/documents into the prompt. Returns symbol_refs for on-demand expansion via rsym_expand.',
      inputSchema: {
        query: z.string().min(1).describe('Current user question or reasoning task.'),
        max_tokens: z
          .number()
          .int()
          .min(60)
          .max(4000)
          .default(400)
          .describe('Maximum symbolic token budget to return.'),
        include_constraints: z
          .boolean()
          .default(true)
          .describe('Preserve explicit epistemic/scientific/safety CONSTRAINT lines verbatim.'),
        auto_expand_if_under_tokens: z
          .number()
          .int()
          .min(0)
          .max(2000)
          .default(0)
          .describe(
            'Optional two-hop mitigation: if exactly 1 record matches and its canonical text fits under this token count, return canonical evidence in 1 hop.'
          ),
      },
    },
    async ({ query, max_tokens, include_constraints, auto_expand_if_under_tokens }) => {
      const result = engine.context({
        query,
        maxTokens: max_tokens,
        includeConstraints: include_constraints,
        autoExpandIfUnderTokens: auto_expand_if_under_tokens,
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
  );

  server.registerTool(
    'rsym_expand',
    {
      title: 'RSYM Expand (Canonical Recovery)',
      description:
        'Recover the full verbatim canonical record, provenance metadata, and SHA-256 integrity proof behind any symbolId (e.g. SYM_ENOKI_01) or sourceId (e.g. dataset_001).',
      inputSchema: {
        ref_id: z
          .string()
          .min(1)
          .describe('Symbol ID, Canonical ID, or Source ID returned by rsym_context.'),
      },
    },
    async ({ ref_id }) => {
      const res = engine.expand(ref_id);
      if (!res.ok) {
        return {
          isError: true,
          content: [{ type: 'text', text: res.error }],
        };
      }

      const body = [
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
      ].join('\n');

      return {
        content: [{ type: 'text', text: body }],
      };
    }
  );

  server.registerTool(
    'rsym_store',
    {
      title: 'RSYM Store (Canonical + Symbolic Index)',
      description:
        'Store new validated information in Canonical Memory (with PII redaction and durable/volatile tier enforcement) and derive its SHA-256-verified Symbolic Memory card.',
      inputSchema: {
        title: z.string().min(1).describe('Concise human-readable title.'),
        project: z.string().min(1).describe('Short project code, e.g. ENOKI.'),
        source_id: z.string().min(1).describe('Unique provenance source ID, e.g. dataset_001.'),
        domain: z
          .string()
          .optional()
          .describe('Domain tag. "biometric" or "ephemeral" is automatically forced to volatile RAM.'),
        tier: z
          .enum(['durable', 'volatile'])
          .optional()
          .describe('Storage tier ("durable" = SQLite; "volatile" = RAM only).'),
        canonical_text: z
          .string()
          .min(16)
          .describe('Full verbatim original notes, evidence, or decision record.'),
        observations: z
          .array(z.string())
          .optional()
          .describe('Optional pre-structured factual observations (avoids write-time LLM extraction).'),
        constraints: z
          .array(z.string())
          .optional()
          .describe('Explicit epistemic/safety caveats that compression must never drop.'),
        open_tasks: z.array(z.string()).optional().describe('Unresolved next questions or tasks.'),
      },
    },
    async (args) => {
      const res = await engine.store({
        title: args.title,
        project: args.project,
        sourceId: args.source_id,
        domain: args.domain,
        tier: args.tier,
        canonicalText: args.canonical_text,
        observations: args.observations,
        constraints: args.constraints,
        openTasks: args.open_tasks,
      });

      if (!res.ok) {
        return {
          isError: true,
          content: [{ type: 'text', text: res.error }],
        };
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
                piiRedactions: res.piiRedactions,
              },
              null,
              2
            ),
          },
        ],
      };
    }
  );

  server.registerTool(
    'rsym_update_canonical',
    {
      title: 'RSYM Update Canonical (Marks STALE_DRIFT)',
      description:
        'Update canonical text in place without silently rewriting its symbolic card, marking the record STALE_DRIFT until explicit rsym_reindex.',
      inputSchema: {
        ref_id: z.string().min(1).describe('Symbol ID, Canonical ID, or Source ID to update.'),
        canonical_text: z.string().min(16).describe('New full verbatim canonical text.'),
        title: z.string().optional().describe('Optional new title.'),
        constraints: z.array(z.string()).optional().describe('Optional replacement constraint list.'),
        open_tasks: z.array(z.string()).optional().describe('Optional replacement open task list.'),
      },
    },
    async (args) => {
      const res = engine.updateCanonical({
        refId: args.ref_id,
        canonicalText: args.canonical_text,
        title: args.title,
        constraints: args.constraints,
        openTasks: args.open_tasks,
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
  );

  server.registerTool(
    'rsym_reindex',
    {
      title: 'RSYM Reindex (Clear STALE_DRIFT)',
      description:
        'Explicitly re-derive and re-verify a symbolic card from its authoritative canonical record, clearing STALE_DRIFT.',
      inputSchema: {
        ref_id: z.string().min(1).describe('Symbol ID, Canonical ID, or Source ID to reindex.'),
        observations: z.array(z.string()).optional().describe('Optional pre-structured observations.'),
        constraints: z.array(z.string()).optional().describe('Optional caller constraints to merge.'),
        open_tasks: z.array(z.string()).optional().describe('Optional open tasks to merge.'),
      },
    },
    async (args) => {
      const res = await engine.reindex({
        refId: args.ref_id,
        observations: args.observations,
        constraints: args.constraints,
        openTasks: args.open_tasks,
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
  );

  return server;
}
