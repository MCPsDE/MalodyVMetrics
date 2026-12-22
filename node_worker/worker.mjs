import { constants as fsConstants } from "node:fs";
import { access, realpath, stat } from "node:fs/promises";
import { createInterface } from "node:readline";
import { isAbsolute, join, relative, resolve } from "node:path";
import { pathToFileURL } from "node:url";

let modulesPromise;
const customModules = new Map();
class WorkerInitializationError extends Error {}

for (const name of [
    "MM_RC10_BETA_4K",
    "MM_RC10_BETA_5K",
    "MM_RC10_BETA_6K",
    "MM_RC10_BETA_7K",
    "MM_RC10_BETA_8K",
    "MM_RC10_BETA_9K",
    "MM_RC10_BETA_10K",
    "MM_RC_END_BETA",
    "MM_RC_END_GBETA",
    "MM_RC_END_SIGMA",
    "MM_RC_END_EMA",
    "MM_RC_END_T0",
]) {
    delete process.env[name];
}
globalThis.__V11 = undefined;
globalThis.__MERGE_MODE = undefined;
globalThis.__MERGE_LAMBDA = undefined;

function isRecord(value) {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function messageOf(error) {
    return error instanceof Error ? error.message : String(error);
}

async function assertReadableFile(filePath) {
    try {
        await access(filePath, fsConstants.R_OK);
        const fileInfo = await stat(filePath);
        if (!fileInfo.isFile()) {
            throw new Error("path is not a file");
        }
    } catch (error) {
        throw new Error(`Required read-only source module is unavailable at "${filePath}": ${messageOf(error)}`);
    }
}

async function importSourceModules() {
    try {
        const configuredRoot = process.env.MALODY_REWORK_ROOT?.trim();
        if (!configuredRoot) {
            throw new Error("MALODY_REWORK_ROOT is not set; set it to the nonebot_plugin_rework directory.");
        }

        const sourceRoot = resolve(configuredRoot);
        const jsRoot = join(sourceRoot, "tosu_plugin", "js");
        const modulePaths = {
            fixedDensity: join(jsRoot, "fixedDensity", "index.js"),
            patternParser: join(jsRoot, "parser", "patternOsuParser.js"),
            findPatterns: join(jsRoot, "patterns", "findPatterns.js"),
        };

        for (const modulePath of Object.values(modulePaths)) {
            await assertReadableFile(modulePath);
        }

        const [fixedDensity, patternParser, patterns] = await Promise.all([
            import(pathToFileURL(modulePaths.fixedDensity).href),
            import(pathToFileURL(modulePaths.patternParser).href),
            import(pathToFileURL(modulePaths.findPatterns).href),
        ]);

        if (typeof fixedDensity.calculateFixedDensity !== "function") {
            throw new Error("fixedDensity/index.js does not export calculateFixedDensity.");
        }
        if (typeof patternParser.parseOsuManiaFromText !== "function") {
            throw new Error("parser/patternOsuParser.js does not export parseOsuManiaFromText.");
        }
        if (typeof patterns.find !== "function") {
            throw new Error("patterns/findPatterns.js does not export find.");
        }

        return {
            calculateFixedDensity: fixedDensity.calculateFixedDensity,
            parseOsuManiaFromText: patternParser.parseOsuManiaFromText,
            findPatterns: patterns.find,
        };
    } catch (error) {
        throw new WorkerInitializationError(
            `Could not initialize algorithm modules: ${messageOf(error)}`,
            { cause: error },
        );
    }
}

function getSourceModules() {
    if (!modulesPromise) {
        modulesPromise = importSourceModules().catch((error) => {
            modulesPromise = undefined;
            throw error;
        });
    }
    return modulesPromise;
}

function parseFourKeyChart(osuText, parseOsuManiaFromText) {
    if (typeof osuText !== "string" || osuText.length === 0) {
        throw new Error("osuText must be a non-empty .osu text string.");
    }

    const mode = osuText.match(/^\s*Mode\s*:\s*(\d+)\s*$/im)?.[1];
    if (mode !== "3") {
        throw new Error(`Only osu!mania charts are supported; Mode=${mode ?? "missing"}.`);
    }
    const chart = parseOsuManiaFromText(osuText);
    if (chart?.Keys !== 4) {
        throw new Error(`Only 4K osu!mania charts are supported; parsed key count was ${String(chart?.Keys)}.`);
    }
    return chart;
}

function normalizeTouchingHoldsForPatternParser(osuText) {
    const lines = osuText.split(/\r?\n/);
    const lastHoldByLane = new Map();
    let section = "";
    let keys = 4;

    for (let index = 0; index < lines.length; index += 1) {
        const line = lines[index];
        const trimmed = line.trim();
        const sectionMatch = trimmed.match(/^\[([^\]]+)\]$/);
        if (sectionMatch) {
            section = sectionMatch[1];
            continue;
        }

        if (section === "Difficulty") {
            const keysMatch = trimmed.match(/^CircleSize\s*:\s*(.+)$/i);
            if (keysMatch) {
                const parsedKeys = Math.trunc(Number.parseFloat(keysMatch[1]));
                if (Number.isFinite(parsedKeys) && parsedKeys > 0) keys = parsedKeys;
            }
            continue;
        }
        if (section !== "HitObjects" || !trimmed || trimmed.startsWith("//")) continue;

        const columns = line.split(",").map((column) => column.trim());
        if (columns.length < 5) continue;
        const x = Number.parseFloat(columns[0]);
        const startTime = Number.parseFloat(columns[2]);
        const objectType = Number.parseInt(columns[3], 10);
        if (!Number.isFinite(x) || !Number.isFinite(startTime) || !Number.isFinite(objectType)) continue;

        let lane = Math.trunc((x / 512) * keys);
        lane = Math.max(0, Math.min(keys - 1, lane));

        if ((objectType & 128) === 0) {
            lastHoldByLane.delete(lane);
            continue;
        }

        const endText = columns[5]?.split(":", 1)[0];
        const parsedEnd = endText ? Number.parseFloat(endText) : Number.NaN;
        const endTime = Math.trunc(parsedEnd);
        if (!Number.isFinite(endTime) || endTime <= startTime || endTime < 0) {
            lastHoldByLane.delete(lane);
            continue;
        }

        const previousHold = lastHoldByLane.get(lane);
        if (previousHold && previousHold.endTime === startTime) {
            const previousColumns = lines[previousHold.index].split(",");
            previousColumns[5] = previousColumns[5].replace(/^[^:]*/, String(endTime));
            lines[previousHold.index] = previousColumns.join(",");
            lines[index] = "";
            previousHold.endTime = endTime;
            continue;
        }

        lastHoldByLane.set(lane, { index, endTime });
    }

    return lines.join("\n");
}

async function executeRequest(request) {
    if (!isRecord(request)) {
        throw new Error("Each JSONL request must be a JSON object.");
    }
    if (!isRecord(request.options ?? {})) {
        throw new Error("options must be a JSON object when provided.");
    }
    if (typeof request.op !== "string") {
        throw new Error("op must be \"classify\", \"difficulty\", or \"customModule\".");
    }
    if (request.op === "customModule") {
        return executeCustomModule(request.options);
    }
    if (request.op !== "classify" && request.op !== "difficulty") {
        throw new Error(`Unsupported op "${request.op}"; expected "classify" or "difficulty".`);
    }
    if (typeof request.osuText !== "string" || request.osuText.length === 0) {
        throw new Error("osuText must be a non-empty .osu text string.");
    }

    const modules = await getSourceModules();
    const patternInput = request.op === "classify"
        ? normalizeTouchingHoldsForPatternParser(request.osuText)
        : request.osuText;
    const chart = parseFourKeyChart(patternInput, modules.parseOsuManiaFromText);

    if (request.op === "classify") {
        const matches = modules.findPatterns(chart);
        const result = matches.map((match) => {
            if (
                !match
                || typeof match.Pattern !== "string"
                || !Number.isFinite(match.Start)
                || !Number.isFinite(match.End)
            ) {
                throw new Error("The classifier returned a match with invalid family or interval values.");
            }

            return {
                family: match.Pattern,
                subtype: match.SpecificType ?? null,
                start_ms: match.Start,
                end_ms: match.End,
            };
        });
        return result;
    }

    if (request.op === "difficulty") {
        const options = request.options ?? {};
        const rate = options.rate === undefined ? 1 : options.rate;
        if (typeof rate !== "number" || !Number.isFinite(rate) || rate <= 0) {
            throw new Error("options.rate must be a finite number greater than zero.");
        }

        const difficulty = modules.calculateFixedDensity(request.osuText, rate);
        const rcValue = Number.isFinite(difficulty?.rcValue) ? difficulty.rcValue : null;
        const lnValue = Number.isFinite(difficulty?.lnValue) ? difficulty.lnValue : null;
        return {
            rcValue,
            lnValue,
        };
    }

}

async function executeCustomModule(options) {
    const configuredRoot = process.env.MALODY_METRICS_MODULES_ROOT?.trim();
    if (!configuredRoot) {
        throw new Error("MALODY_METRICS_MODULES_ROOT is not set.");
    }
    if (typeof options.modulePath !== "string" || !options.modulePath.trim()) {
        throw new Error("options.modulePath must identify a trusted .mjs entrypoint.");
    }
    if (typeof options.moduleFingerprint !== "string" || !options.moduleFingerprint.trim()) {
        throw new Error("options.moduleFingerprint is required.");
    }
    if (!isRecord(options.payload)) {
        throw new Error("options.payload must be a JSON object.");
    }
    const rootPath = await realpath(resolve(configuredRoot));
    const modulePath = await realpath(resolve(options.modulePath));
    const relativePath = relative(rootPath, modulePath);
    if (
        !relativePath
        || relativePath === ".."
        || relativePath.startsWith(`..${process.platform === "win32" ? "\\" : "/"}`)
        || isAbsolute(relativePath)
        || !relativePath.toLowerCase().endsWith(".mjs")
    ) {
        throw new Error("Custom JavaScript modules must reside inside the trusted module root as .mjs files.");
    }
    const fileInfo = await stat(modulePath);
    if (!fileInfo.isFile()) {
        throw new Error("Custom module entrypoint is not a regular file.");
    }

    let cached = customModules.get(modulePath);
    if (!cached || cached.fingerprint !== options.moduleFingerprint) {
        const moduleUrl = pathToFileURL(modulePath);
        moduleUrl.searchParams.set("fingerprint", options.moduleFingerprint);
        const imported = await import(moduleUrl.href);
        const run = typeof imported.run === "function"
            ? imported.run
            : typeof imported.default === "function"
                ? imported.default
                : null;
        if (!run) {
            throw new Error("Custom JavaScript module must export run(payload).");
        }
        cached = { fingerprint: options.moduleFingerprint, run };
        customModules.set(modulePath, cached);
    }

    const result = await cached.run(options.payload);
    if (result === undefined) {
        throw new Error("Custom JavaScript module returned undefined.");
    }
    const serialized = JSON.stringify(result);
    if (serialized === undefined) {
        throw new Error("Custom JavaScript module returned a non-JSON value.");
    }
    return JSON.parse(serialized);
}

async function handleLine(line) {
    let request;
    let id = null;

    try {
        request = JSON.parse(line);
        if (isRecord(request) && Object.hasOwn(request, "id")) {
            id = request.id;
        }
        const result = await executeRequest(request);
        process.stdout.write(`${JSON.stringify({ id, ok: true, result })}\n`);
    } catch (error) {
        const message = messageOf(error);
        console.error(`[node_worker] request failed${id === null ? "" : ` (id=${JSON.stringify(id)})`}: ${message}`);
        const errorKind = error instanceof WorkerInitializationError ? "worker" : "request";
        process.stdout.write(`${JSON.stringify({ id, ok: false, error: message, error_kind: errorKind })}\n`);
    }
}

const input = createInterface({
    input: process.stdin,
    crlfDelay: Infinity,
});

for await (const line of input) {
    await handleLine(line);
}
