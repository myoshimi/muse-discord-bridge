// Local compatibility probes for #24 and #88. No production endpoints or credentials.
import { DurableObject } from "cloudflare:workers";
import scenario from "./schema.js";

function check(ok, message) {
  if (!ok) throw new Error(message);
}

function rejects(fn, pattern) {
  try {
    fn();
  } catch (err) {
    if (pattern.test(err.message)) return;
    throw err;
  }
  throw new Error("Expected rejection matching " + pattern);
}

// Use unsigned 64-bit decimal strings at both boundaries. The DB representation
// must sort numerically, even across a change in the number of digits.
function id(value) {
  check(typeof value === "string" && /^(0|[1-9][0-9]{0,19})$/.test(value), "invalid ID");
  check(BigInt(value) < 2n ** 64n, "ID overflow");
  return value.padStart(20, "0");
}

function migrate(storage) {
  const sql = storage.sql;
  sql.exec("CREATE TABLE IF NOT EXISTS versions (version INTEGER PRIMARY KEY)");
  const { version } = sql.exec("SELECT COALESCE(MAX(version),0) AS version FROM versions").one();
  check(version === (scenario.restart ? scenario.migrations.length : 0), "schema version");
  rejects(
    () =>
      storage.transactionSync(() => {
        sql.exec("CREATE TABLE aborted_migration (id TEXT)");
        sql.exec("INSERT INTO versions VALUES (?)", version + 1);
        throw new Error("abort migration");
      }),
    /^abort migration$/,
  );
  check(sql.exec("SELECT COUNT(*) AS n FROM versions").one().n === version, "version advanced");
  rejects(() => sql.exec("SELECT * FROM aborted_migration"), /no such table/);
  scenario.migrations.forEach((batch, index) => {
    if (index < version) return;
    storage.transactionSync(() => {
      for (const statement of batch) sql.exec(statement);
      sql.exec("INSERT INTO versions VALUES (?)", index + 1);
    });
  });
}

function checkSql(storage) {
  const sql = storage.sql;
  const exec = (statement, ...args) => sql.exec(statement, ...args);
  rejects(() => exec("PRAGMA journal_mode = WAL"), /SQLITE_AUTH/);
  rejects(() => exec("PRAGMA user_version"), /SQLITE_AUTH/);
  rejects(() => exec("PRAGMA user_version = 7"), /SQLITE_AUTH/);
  rejects(() => exec("BEGIN IMMEDIATE"), /transactionSync/);
  check(exec("PRAGMA foreign_keys").one().foreign_keys === 1, "foreign keys disabled");

  const { n, text } = exec(
    "SELECT 9007199254740993 AS n, CAST(9007199254740993 AS TEXT) AS text",
  ).one();
  check(n === 2 ** 53 && text === String(2n ** 53n + 1n), "integer conversion changed");
  migrate(storage);

  rejects(() => id(Number.MAX_SAFE_INTEGER), /invalid ID/);
  rejects(() => id(String(2n ** 64n)), /ID overflow/);
  const thread = id("1");
  // Consecutive IDs above the safe range that JS Number cannot distinguish.
  const lower = id(String(2n ** 53n + 3n));
  const upper = id(String(2n ** 53n + 4n));
  check(Number(lower) === Number(upper), "bad precision-loss fixture");
  const max = id(String(2n ** 64n - 1n));
  const accept = (message, target = thread) =>
    exec(
      `INSERT OR IGNORE INTO inbound_messages
          (discord_message_id, discord_thread_id, state, received_at, updated_at)
          VALUES (?, ?, 'pending', 't', 't') RETURNING discord_message_id`,
      message,
      target,
    ).toArray().length;
  if (!scenario.restart) {
    exec(
      `INSERT INTO thread_map
          (discord_thread_id, forum_channel_id, guild_id, thread_title, muse_session_id, created_at, updated_at)
          VALUES (?, ?, ?, 'test', 'session', 't', 't')`,
      thread,
      id("2"),
      id("3"),
    );
    rejects(() => accept(lower, id("4")), /FOREIGN KEY/);
    rejects(
      () =>
        storage.transactionSync(() => {
          accept(lower);
          throw new Error("interrupt");
        }),
      /^interrupt$/,
    );
    check(
      accept(upper) === 1 && accept(lower) === 1 && accept(max) === 1,
      "ID collision or rollback",
    );
    for (const cursor of [id("10"), id("9")]) {
      exec(
        `INSERT INTO backfill_unread VALUES (?, ?, 't')
            ON CONFLICT(discord_thread_id) DO UPDATE SET
            after_message_id = MIN(after_message_id, excluded.after_message_id)`,
        thread,
        cursor,
      );
    }
    exec(`INSERT INTO outbound_messages
          (muse_message_id, muse_session_id, state, body, created_at, updated_at)
          VALUES ('reply', 'session', 'pending', 'test', 't', 't')`);
    exec(
      `UPDATE outbound_messages SET discord_message_ids = json_insert('[]', '$[#]', ?)
          WHERE muse_message_id = 'reply'`,
      upper,
    );
  }

  check(accept(upper) === 0, "duplicate inbound accepted");
  const ordered = exec(
    "SELECT discord_message_id FROM inbound_messages ORDER BY discord_message_id",
  )
    .toArray()
    .map((row) => row.discord_message_id);
  check(ordered.join() === [lower, upper, max].join(), "incorrect pending order");
  check(BigInt(ordered[1]).toString() === String(2n ** 53n + 4n), "API ID round trip");
  const latest = exec(
    "SELECT MAX(discord_message_id) AS last, COUNT(*) AS n FROM inbound_messages",
  ).one();
  check(latest.n === 3 && latest.last === max, "incorrect backfill start");
  const unread = exec("SELECT after_message_id FROM backfill_unread").one();
  check(unread.after_message_id === id("9"), "older unread cursor lost");
  const duplicate = exec(`INSERT OR IGNORE INTO outbound_messages
      (muse_message_id, muse_session_id, state, body, created_at, updated_at)
      VALUES ('reply', 'session', 'pending', 'duplicate', 't', 't') RETURNING muse_message_id`);
  check(duplicate.toArray().length === 0, "duplicate outbound accepted");
  const chunks = exec(
    "SELECT discord_message_ids FROM outbound_messages WHERE state = 'pending'",
  ).one();
  check(JSON.parse(chunks.discord_message_ids)[0] === upper, "lost or rounded chunk ID");
  console.log(
    "Schema",
    scenario.migrations.length,
    scenario.restart ? "reopened" : "created",
    "and ledger checks passed",
  );
}

async function checkTransport() {
  const { subtle } = crypto;
  const pair = () => subtle.generateKey("X25519", false, ["deriveBits"]);
  const [a, b] = await Promise.all([pair(), pair()]);
  const raw = await subtle.exportKey("raw", b.publicKey);
  check(raw.byteLength === 32, "X25519 key length");

  const response = await fetch("https://peer.invalid/echo", {
    headers: { Upgrade: "websocket", Authorization: "Bearer local-test" },
  });
  check(response.status === 101 && response.webSocket, "local upgrade rejected");
  const ws = response.webSocket;
  ws.binaryType = "arraybuffer";
  ws.accept();
  try {
    const echo = new Promise((resolve, reject) => {
      ws.addEventListener("message", ({ data }) => resolve(data), { once: true });
      ws.addEventListener("error", () => reject(new Error("echo failed")));
      ws.addEventListener("close", () => reject(new Error("echo closed")));
    });
    ws.send(raw);
    const bytes = await echo;
    check(bytes instanceof ArrayBuffer, "not a binary frame");
    const peer = await subtle.importKey("raw", bytes, "X25519", false, []);
    const derive = (key, remote) => subtle.deriveBits({ name: "X25519", public: remote }, key, 256);
    const ab = new Uint8Array(await derive(a.privateKey, peer));
    const ba = new Uint8Array(await derive(b.privateKey, a.publicKey));
    check(ab.length === 32 && ab.every((byte, i) => byte === ba[i]), "key agreement");
    console.log("Local WebSocket upgrade, binary echo and X25519 passed");
  } finally {
    ws.close(1000);
  }
}

export class Probe extends DurableObject {
  async verify() {
    checkSql(this.ctx.storage);
    await this.ctx.storage.sync();
    await checkTransport();
  }
}

export default {
  async test(ctrl, env) {
    await env.PROBES.getByName("probe").verify();
  },
};
