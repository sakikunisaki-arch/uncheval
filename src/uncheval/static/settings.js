// Settings. Each section is saved with its own button, so nothing changes while typing.

import { ask, button, check, doing, field, folded, h, notice, options, redraw, show, toast } from "./dom.js";
import { t } from "./i18n.js";
import { api, app, checkModel, emit, get, listen, post } from "./store.js";

const SECTIONS = [["language", "Language"], ["model", t("モデル")], ["resolve", t("Resolve との接続")], ["chat", t("チャット")], ["other", t("そのほか")], ["prompt", t("システムプロンプト")]];
const RISKS = [["read", t("読むだけ")], ["view", t("表示を変える")], ["edit", t("タイムラインを変える")], ["danger", t("元に戻しにくい")]];

export async function saveConfig(changes) {
  const answer = await api("PATCH", "/api/config", { changes });
  Object.assign(app.state, answer);
  emit("config");
  return answer;
}

export function settingsPage(root, section, signal) {
  const current = SECTIONS.some(([key]) => key === section) ? section : "model";
  const body = h("section", { class: "panel settings-body" });
  root.replaceChildren(h("div", { class: "guided settings" },
    h("nav", { class: "rail panel", "aria-label": t("設定の項目") }, SECTIONS.map(([key, label]) => h("a", { class: `rail-row ${key === current ? "current" : ""}`, href: `#/settings/${key}`, "aria-current": key === current ? "page" : undefined }, h("span", { class: "rail-name" }, label)))),
    body));
  body.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.isComposing && ["text", "password", "number"].includes(event.target.type)) body.querySelector(".btn.primary")?.click();
  });
  ({ language: languages, model, resolve, chat, other, prompt })[current](body, signal);
}

const lines = (text) => text.split("\n").map((t) => t.trim()).filter(Boolean);

/** In both languages, so that it can be found by somebody who cannot read the one in use. */
function languages(body) {
  const pick = h("select", { lang: "mul", onchange: () => doing(pick, async () => {
    await saveConfig({ language: pick.value });
    location.reload(); // every text of the window is made anew
  }) }, options(Object.entries(app.state.languages), app.state.config.language));
  show(body, h("h1", {}, "Language"), field("Language / 言語", pick),
    h("p", { class: "quiet" }, t("画面、モデルへの指示、理由やマーカーの言葉が変わります。素材で話されている言語は、作業を始めるときに選びます。作成済みの案の理由と、作業中のものは、元の言語のままです。")));
}

function model(body, signal) {
  const cfg = app.state.config;
  const url = h("input", { type: "text", value: cfg.llm_base_url, spellcheck: "false" });
  const preset = h("select", { "aria-label": t("よく使う接続先"), onchange: () => preset.value && ((url.value = preset.value), external()) }, options([["", t("接続先を選ぶ")], ...app.state.servers.map((x) => [x.url, x.name])], ""));
  const key = h("input", { type: "password", autocomplete: "off", placeholder: cfg.llm_api_key_set ? t("設定済み（変えるときだけ入力）") : t("必要な場合だけ入力") });
  const forget = cfg.llm_api_key_set ? button(t("消す"), (event) => doing(event.currentTarget, async () => {
    if (!(await ask({ title: t("保存したトークンを消します"), text: t("このアプリからだけ消えます。サーバー側のトークンは、そのまま残ります。"), yes: t("消す"), danger: true }))) return;
    await saveConfig({ llm_api_key: "" });
    show(body);
    model(body, signal);
  }), { small: true }) : null;
  const pick = h("select", {});
  const context = h("input", { type: "number", class: "num", min: 0, value: cfg.llm_context_tokens || "", placeholder: t("自動") });
  const vision = h("select", {}, options([["auto", t("サーバーの情報に従う")], ["on", t("読める")], ["off", t("読めない")]], cfg.llm_vision));
  const wait = h("input", { type: "number", class: "num short", min: 10, max: 7200, value: cfg.llm_first_token_timeout });
  const heat = h("input", { type: "number", class: "num short", min: 0, max: 2, step: 0.1, value: cfg.temperature });
  const allow = check(t("このサーバーへ、番組の文字起こしと静止画を送ることを許可する"), cfg.allow_external_llm, null, t("社内のネットワークの外にあるサーバーです。素材の内容が外へ出ます。"));
  // Only decides what to show. The server checks the address itself before anything is sent.
  const local = () => /^($|localhost|127\.|10\.|192\.168\.|172\.(1[6-9]|2\d|3[01])\.|\[?::1|[^./:]+(:|\/|$)|[^/:]+\.local(:|\/|$))/i.test(url.value.trim().replace(/^https?:\/\//i, ""));
  const moved = () => url.value.trim() !== app.state.config.llm_base_url;
  const external = () => {
    allow.hidden = local();
    if (moved()) allow.box.checked = false; // permission is given to one server, not to any
  };
  url.addEventListener("input", external);
  external();
  const answer = h("div", { "aria-live": "polite" });

  function draw() {
    const llm = app.llm;
    const rows = (llm?.models || []).map((m) => [m.id, `${m.name || m.id}${m.loaded === true ? t("　読み込み済み") : m.loaded === false ? t("　未読み込み") : ""}`]);
    const saved = app.state.config.llm_model;
    if (saved && !rows.some(([id]) => id === saved)) rows.unshift([saved, t`${saved}　一覧にありません`]);
    if (llm?.error?.code === "external") allow.hidden = false;
    if (document.activeElement !== pick) show(pick, options([["", t("読み込み済みのモデルを使う")], ...rows], saved));
    show(answer, !llm ? null : llm.error ? modelProblem(llm) : notice("ok", t`${llm.current.name || llm.current.id} を使えます。コンテキスト長 ${llm.context.toLocaleString()} トークン${llm.context_known ? "" : t("（推定）")}、画像は${llm.vision ? t("読めます") : t("読めません")}。`),
      llm?.current && llm.context < 16000 ? notice("warn", t("コンテキスト長が短めです。16,000 トークン以上で読み込むと、途中で止まりにくくなります。")) : null);
  }
  const save = button(t("保存して接続を確かめる"), (event) => doing(event.currentTarget, async () => {
    const changes = { llm_base_url: url.value, llm_model: moved() ? "" : pick.value, llm_context_tokens: Number(context.value) || 0, llm_vision: vision.value, llm_first_token_timeout: Number(wait.value), temperature: Number(heat.value), allow_external_llm: !allow.hidden && allow.box.checked };
    if (key.value) changes.llm_api_key = key.value.trim();
    await saveConfig(changes);
    key.value = "";
    key.placeholder = app.state.config.llm_api_key_set ? t("設定済み（変えるときだけ入力）") : key.placeholder;
    url.value = app.state.config.llm_base_url;
    await checkModel(true);
    draw();
  }), { kind: "primary" });

  show(body, h("h1", {}, t("モデル")), h("p", { class: "lead" }, t("LM Studio など、手元で動くサーバーにつなぎます。モデルの読み込みは、サーバー側で行ってください。")),
    field(t("接続先"), h("span", { class: "row" }, url, preset)), allow,
    field(t("API トークン"), h("span", { class: "row" }, key, forget), t("LM Studio の Developer 画面で認証を有効にしている場合に必要です。")),
    field(t("モデル"), pick),
    folded(t("細かい設定"),
      field(t("コンテキスト長"), h("span", { class: "row" }, context, t("トークン")), t("モデルがこれより短い長さで読み込まれているときは、その長さに合わせます。空欄なら、サーバーが知らせる値を使います。")),
      field(t("画像"), vision),
      field(t("最初の応答を待つ時間"), h("span", { class: "row" }, wait, t("秒"))),
      field(t("ばらつき（temperature）"), heat, t("低いほど、毎回同じような答えになります。"))),
    h("div", { class: "row" }, save), answer);
  listen("llm", draw, signal);
  draw();
  if (!app.llm) checkModel();
}

/** What is wrong with the model server, with the step that solves it. */
export function modelProblem(llm) {
  const { code, message } = llm.error;
  const loads = code === "not_loaded" && app.state.config.llm_model;
  return notice("error", [h("p", {}, message), loads ? h("p", { class: "quiet" }, t("読み込みを許可すると、次に使うときにサーバーが自動で読み込みます。大きなモデルでは、パソコンに強い負荷がかかります。")) : null],
    loads ? [button(t("このモデルの読み込みを許可"), (event) => doing(event.currentTarget, async () => {
      app.llm = await post("/api/llm/allow-load", { model: app.state.config.llm_model });
      emit("llm");
    }), { small: true })] : []);
}

const STATES = { off: t("停止中"), absent: t("ありません"), connecting: t("接続中"), ready: t("接続済み"), failed: t("つながりません") };

function resolve(body, signal) {
  const cfg = app.state.config;
  const official = h("input", { type: "text", value: cfg.official_mcp_command, placeholder: cfg.official_mcp_detected || t("見つかりません"), spellcheck: "false" });
  const command = h("input", { type: "text", value: cfg.mcp_command, placeholder: cfg.mcp_detected || t("見つかりません"), spellcheck: "false" });
  const args = h("textarea", { rows: 2, spellcheck: "false", value: cfg.mcp_args.join("\n") });
  const env = h("textarea", { rows: 3, spellcheck: "false", value: Object.entries(cfg.mcp_env).map(([k, v]) => `${k}=${v}`).join("\n") });
  const status = h("div", { class: "stack", "aria-live": "polite" });
  const draw = () => {
    show(status, [["official", t("Resolve に付属のサーバー"), t("素材とタイムラインの読み取り、新しいタイムラインの作成に使います。")], ["primary", t("sibling MCP server（UnCheval-DaVinci-MCP-Server）"), t("チャットでの細かい編集に使います。なくても、ほかの機能は使えます。")]].map(([key, label, use]) => {
      const { state, error, tools, unfit } = app.state.connections[key];
      const ready = state === "ready";
      return h("div", { class: "server" }, h("i", { class: `dot ${state}` }),
        h("div", {}, h("strong", {}, label), h("small", {}, use), !ready && error ? h("p", { class: "caution" }, error) : null, ready && unfit ? h("p", { class: "caution" }, t("このアプリの想定と合わない操作は、使えなくしています。理由は、「チャット」の「モデルに渡すツール」に出ます。")) : null),
        h("span", {}, ready ? t`接続済み（ツール ${tools}${unfit ? t`、うち ${unfit} は使えません` : ""}）` : STATES[state]));
    }));
  };
  show(body, h("h1", {}, t("Resolve との接続")), h("p", { class: "lead" }, t("DaVinci Resolve Studio 21.1 以降を起動しておきます。環境設定の「外部スクリプトに使用」は「ローカル」にしてください。")), status,
    h("div", { class: "row" }, button(t("つなぎ直す"), (event) => doing(event.currentTarget, () => post("/api/reconnect")))),
    folded(t("サーバーの場所"),
      field(t("Resolve に付属のサーバー"), official, t("空欄なら、自動で見つけた場所を使います。")),
      field("sibling MCP server", command, t("空欄なら、このアプリのフォルダーと並べて置いた UnCheval-DaVinci-MCP-Server を使います。")),
      field(t("引数（1行に1つ）"), args, t("場所を指定したときだけ使います。")), field(t("環境変数（1行に1つ、名前=値）"), env, t("Resolve の場所を示すもの（RESOLVE_SCRIPT_API など）は、自動で付けます。")),
      h("div", { class: "row" }, button(t("保存してつなぎ直す"), (event) => doing(event.currentTarget, async () => {
        const vars = Object.fromEntries(lines(env.value).map((t) => [t.slice(0, t.indexOf("=")).trim(), t.slice(t.indexOf("=") + 1).trim()]).filter(([k]) => k));
        await saveConfig({ official_mcp_command: official.value.trim(), mcp_command: command.value.trim(), mcp_args: lines(args.value), mcp_env: vars });
        toast(t("保存しました。"), { kind: "ok" });
      }), { kind: "primary" }))));
  listen("connections", draw, signal);
  draw();
}

function chat(body, signal) {
  const cfg = app.state.config;
  let mode = cfg.approval_mode;
  // The same rule as needs_approval() in tool_policy.py.
  const modes = [
    ["destructive", t("変更の前に確認する（おすすめ）"), t("配置、移動、トリム、作成、削除など、プロジェクトを変える操作の前にたずねます。")],
    ["always", t("表示の切り替えも確認する"), t("上に加えて、ページ、再生ヘッド、開くタイムラインを変える前にもたずねます。")],
    ["auto", t("配置と移動、取り消しにくい変更だけ確認する"), t("クリップの配置と移動、タイムラインの作成、削除、上書き保存、スクリプトの実行、速度変更の可能性があるクリップの編集の前にたずねます。そのほかの変更は、たずねずに実行します。")],
  ];
  const steps = h("input", { type: "number", class: "num short", min: 1, max: 200, value: cfg.max_steps });
  const tools = h("div", { class: "stack" }, h("p", { class: "quiet" }, t("ツールの一覧を読んでいます。")));
  const profile = h("select", { onchange: (event) => doing(event.currentTarget, async () => (await saveConfig({ tool_profile: profile.value }), drawTools())) }, options([["compact", t("よく使うものだけ（おすすめ）")], ["full", t("すべて")]], cfg.tool_profile));

  async function drawTools() {
    try {
      const { tools: list } = await get("/api/tools", { signal });
      const open = [...tools.querySelectorAll("details[open]")].map((group) => group.dataset.risk);
      redraw(tools, list.length ? RISKS.map(([risk, label]) => {
        const rows = list.filter((t) => t.risk === risk);
        if (!rows.length) return null;
        const group = folded(`${label}　${rows.filter((t) => t.on).length} / ${rows.length}`, rows.map((t) => {
          const row = check(t.label, t.on, (on) => toggle(t, on), t.reason || t.description);
          row.box.disabled = !t.usable; // the server is not there, or does it in another way than this app expects
          return row;
        }));
        group.dataset.risk = risk;
        group.open = open.includes(risk);
        return group;
      }) : null);
    } catch (error) {
      if (!signal.aborted) show(tools, notice("error", error.message));
    }
  }
  async function toggle(tool, on) {
    const { disabled_tools: off, enabled_tools: extra } = app.state.config;
    try {
      await saveConfig({ disabled_tools: on ? off.filter((n) => n !== tool.name) : [...new Set([...off, tool.name])], enabled_tools: on ? [...new Set([...extra, tool.name])] : extra.filter((n) => n !== tool.name) });
    } catch (error) {
      toast(error.message, { kind: "error" });
    }
    await drawTools();
  }

  show(body, h("h1", {}, t("チャット")),
    h("h2", {}, t("変更の前の確認")),
    h("div", { class: "choices", role: "radiogroup", "aria-label": t("変更の前の確認") }, modes.map(([key, label, note]) => h("label", { class: "choice" }, h("input", { type: "radio", name: "mode", value: key, checked: key === mode, onchange: () => (mode = key) }), h("span", {}, label, h("small", {}, note))))),
    field(t("続けて行う手数の上限"), h("span", { class: "row" }, steps, t("手")), t("ここまで進んだら、いったん止まって続けるかをたずねます。")),
    h("p", { class: "quiet" }, t("いつも守ってほしいことは、"), h("a", { href: "#/settings/prompt" }, t("システムプロンプト")), t("に書きます。")),
    h("div", { class: "row" }, button(t("保存"), (event) => doing(event.currentTarget, async () => {
      await saveConfig({ approval_mode: mode, max_steps: Number(steps.value) });
      toast(t("保存しました。"), { kind: "ok" });
    }), { kind: "primary" })),
    h("h2", {}, t("モデルに渡すツール")), field(t("範囲"), profile, t("少ないほど、小さなモデルでも選び間違えにくくなります。")), tools);
  listen("connections", drawTools, signal);
  drawTools();
}

function other(body) {
  const keys = [[t("画面の切り替え"), "Ctrl + 1 / 2 / 3"], [t("設定"), "Ctrl + ,"], [t("元に戻す / やり直す"), "Ctrl + Z / Ctrl + Y"], [t("カットや区間の移動"), "↑ ↓"], [t("カットの並べ替え"), "Alt + ↑ ↓"], [t("カットを外す"), "Delete"], [t("カットを固定する / 解く"), "L"], [t("選んだ行をカットに加える"), "Enter"], [t("残す / 要確認 / 外す候補"), "1 / 2 / 3"], [t("モデルの判定に戻す"), "0"], [t("まとめて選ぶ"), "Shift + ↑ ↓"]];
  show(body, h("h1", {}, t("そのほか")), h("h2", {}, t("データの場所")), h("p", {}, h("code", {}, app.state.folder)), h("p", { class: "quiet" }, t("設定、作業の記録、ログが入っています。素材の映像は入りません。")),
    h("div", { class: "row" }, button(t("フォルダーを開く"), (event) => doing(event.currentTarget, () => post("/api/open-folder")))),
    h("h2", {}, t("キー操作")), h("dl", { class: "facts" }, keys.map(([k, v]) => [h("dt", {}, k), h("dd", { class: "num" }, v)])),
    h("p", { class: "quiet" }, `UnCheval ${app.state.version}`));
}

function prompt(body, signal) {
  const cfg = app.state.config;
  const parts = [
    ["digest", "digest_prompt", t("ダイジェスト"), t("例: 静かに始めて、余韻を残して終える。ナレーションより、出演者の言葉を優先する"), t("要約、構成、場所探し、画の評価、カット選びの全部に効きます。2,000文字まで。")],
    ["sort", "sorting_prompt", t("素材整理"), t("例: カメラが動き始めるまでの待ちは、外す候補にする。笑い声のある所は残す"), t("見分けるときと、画を見るときに効きます。2,000文字まで。")],
    ["chat", "system_prompt", t("チャット"), t("例: 報告は箇条書きで短く。ナレーションは A1、音楽は A3 に置く"), t("もともとの「守ること」と食い違うときは、「守ること」が優先されます。")],
  ].map(([kind, key, label, example, note]) => ({ kind, key, label, note, own: h("textarea", { rows: 6, value: cfg[key], placeholder: example, maxlength: kind === "chat" ? undefined : 2000 }), built: h("div", { class: "stack" }) }));

  show(body, h("h1", {}, t("システムプロンプト")),
    h("p", { class: "lead" }, t("モデルにいつも守ってほしいことを書きます。もともとの指示に書き足す形で、次に始める作業から効きます。今回だけの指示は、作業の「伝えておくこと」に書きます。")),
    parts.map((p) => [field(p.label, p.own, p.note), folded(t`${p.label}の、もともとの指示を見る`, p.built)]),
    h("p", { class: "quiet" }, t("カットの長さ合わせや、素材整理で切り過ぎを防ぐ決まりは、アプリが守ります。ここに書いても変わりません。")),
    h("div", { class: "row" }, button(t("保存"), (event) => doing(event.currentTarget, async () => {
      await saveConfig(Object.fromEntries(parts.map((p) => [p.key, p.own.value])));
      toast(t("保存しました。次に始める作業から使います。"), { kind: "ok" });
    }), { kind: "primary" })));
  get("/api/prompts", { signal }).then((texts) => {
    for (const p of parts) show(p.built, texts[p.kind].map(({ title, text }) => [h("strong", {}, title), h("pre", {}, text)]));
  }, (error) => {
    if (!signal.aborted) for (const p of parts) show(p.built, notice("error", error.message));
  });
}
