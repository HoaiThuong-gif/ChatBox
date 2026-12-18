const $ = (selector) => document.querySelector(selector);
const form = $("#chat-form");
const questionInput = $("#question");
const historyList = $("#conversation-list");
const messages = $("#messages");
const conversation = $(".conversation");
const chatView = $("#chat-view");
const memoryView = $("#memory-view");
const rulesView = $("#rules-view");
const chatError = $("#chat-error");
const waiting = $("#waiting");
const memoryFeedback = $("#memory-feedback");
const newButton = $("#new-conversation");
const memoryButton = $("#open-memory");
const rulesButton = $("#open-rules");
const rulesFeedback = $("#rules-feedback");
const documentInput = $("#document-file");
const modeInput = $("#answer-mode");

let conversations = [];
let active = null;
let attachments = [];
let busy = false;
let memoryQuery = "";
let editedRule = null;
const reprocessing = new Set();
const pendingTurns = new Map();
const workspace = $(".workspace");
const accountRequests = new AbortController();
const accountChannel = new BroadcastChannel("chatbox-account");
let currentUser = null;
let registering = false;

function element(tag, text, className) {
    const node = document.createElement(tag);
    if (text) node.textContent = text;
    if (className) node.className = className;
    return node;
}

function fileCard(file, remove) {
    const card = element("div", "", "file-card");
    const extension = file.filename.split(".").pop().toUpperCase();
    card.append(element("span", extension, "file-type"));
    const name = element(file.document_id && !remove ? "a" : "span", file.filename, "file-name");
    if (name.tagName === "A") name.href = `/api/attachments/${file.document_id}`;
    card.append(name);
    if (remove) {
        const button = element("button", "×", "remove-file");
        button.type = "button";
        button.setAttribute("aria-label", `Bỏ tệp ${file.filename}`);
        button.addEventListener("click", remove);
        card.append(button);
    }
    return card;
}

function renderReadDocument(document) {
    const details = element("details", "", "read-document");
    details.open = true;
    details.append(element("summary", document.filename));
    if (document.review_reason) details.append(element("p", document.review_reason, "memory-meta"));
    for (const [index, section] of document.sections.entries()) {
        const text = element("pre", section.text, "document-text");
        text.tabIndex = 0;
        if (section.page === null) {
            details.append(text);
        } else {
            const page = element("details", "", "document-page");
            page.open = index === 0;
            page.append(element("summary", `Trang ${section.page}`), text);
            details.append(page);
        }
    }
    return details;
}

// Parse only pipe tables in older replies. All other input stays literal text.
function markdownBlocks(content) {
    const blocks = [], lines = content.split(/\r?\n/);
    const cells = line => line.trim().replace(/^\||(?<!\\)\|$/g, "").split(/(?<!\\)\|/)
        .map(value => value.trim().replace(/\\\|/g, "|"));
    let text = [], fenced = false;
    function flush() {
        if (text.length) blocks.push({type: "text", content: text.join("\n")});
        text = [];
    }
    for (let i = 0; i < lines.length; i++) {
        if (/^\s*(?:~~~|\x60\x60\x60)/.test(lines[i])) fenced = !fenced;
        if (!fenced && lines[i].includes("|") && lines[i+1]?.includes("|")) {
            const columns = cells(lines[i]), rule = cells(lines[i+1]);
            if (columns.length > 1 && columns.length === rule.length && rule.every(x => /^:?-{3,}:?$/.test(x))) {
                const rows = [];
                while (lines[i+2]?.includes("|")) {
                    const row = cells(lines[i+2]);
                    if (row.length !== columns.length) break;
                    rows.push(row);
                    i++;
                }
                if (rows.length) {
                    flush();
                    blocks.push({type: "table", columns, rows});
                    i++;
                    continue;
                }
            }
        }
        text.push(lines[i]);
    }
    flush();
    return blocks;
}

function answerTable({columns, rows}) {
    const wrap = element("section", "", "answer-grid");
    const scroll = element("div", "", "answer-scroll");
    scroll.tabIndex = 0;
    const table = element("table", "", "answer-table");
    const numeric = columns.map((_, i) => rows.every(row => /^(?:[+-]?\d|—$)/.test(row[i])));
    const head = table.createTHead(), body = table.createTBody();
    for (const [index, values] of [columns, ...rows].entries()) {
        const row = (index ? body : head).insertRow();
        values.forEach((value, i) => {
            const cell = document.createElement(index ? "td" : "th");
            cell.textContent = value;
            if (!index) cell.scope = "col";
            if (numeric[i]) cell.className = "numeric";
            row.append(cell);
        });
    }
    const copy = element("button", "Sao chép bảng", "table-copy");
    copy.type = "button";
    copy.addEventListener("click", async () => {
        const safe = value => String(value).replace(/[\t\r\n]/g, " ").replace(/^\s*[=+@-]/, "'$&");
        const tsv = [columns, ...rows].map(row => row.map(safe).join("\t")).join("\n");
        try {
            await navigator.clipboard.writeText(tsv);
            copy.textContent = "Đã sao chép";
        } catch {
            const range = document.createRange();
            range.selectNodeContents(table);
            const selection = window.getSelection();
            selection.removeAllRanges();
            selection.addRange(range);
            copy.textContent = "Nhấn Ctrl+C để sao chép";
        }
        setTimeout(() => { copy.textContent = "Sao chép bảng"; }, 2500);
    });
    scroll.append(table);
    wrap.append(copy, scroll);
    return wrap;
}

function appendMessage(role, content, sources = [], files = [], cached = false, readDocuments = [], status = {}) {
    const message = element("article", "", `message message--${role}`);
    message.append(element("h3", role === "user" ? "Bạn" : "AI"));
    if (files.length) {
        const cards = element("div", "", "file-list");
        cards.append(...files.map((file) => fileCard(file)));
        message.append(cards);
    }
    if (status.clarification) message.append(element("p", "Cần làm rõ câu hỏi", "cache-note"));
    if (role === "assistant") {
        const blocks = status.blocks?.length ? status.blocks : markdownBlocks(content || "");
        for (const block of blocks) {
            if (block.type === "table") message.append(answerTable(block));
            else if (block.content) message.append(element("p", block.content));
        }
    } else if (content) message.append(element("p", content));
    if (status.interpreted_question) {
        const context = element("details", "", "source");
        context.append(element("summary", "Câu hỏi dùng để tìm nguồn"), element("p", status.interpreted_question));
        message.append(context);
    }
    for (const document of readDocuments) message.append(renderReadDocument(document));
    const originLabel = { memory: "Memory", qwen: "Kiến thức chung Qwen",
        mixed: "Kết hợp Memory và Qwen", insufficient: "Không đủ căn cứ" };
    const origin = originLabel[status.answer_origin];
    if (origin) message.append(element("p", origin, "cache-note answer-origin"));
    if (status.cache_kind || cached) {
        const kind = status.cache_kind === "semantic" ? "Semantic cache" : "Exact cache";
        message.append(element("p", `Dùng lại câu trả lời đã lưu · ${kind}`, "cache-note answer-cache"));
    } else if (origin) message.append(element("p", "Xử lý mới", "cache-note"));
    if (status.search_status === "keyword" || status.search_status === "partial") {
        const summary = status.search_status === "keyword" ? "Lượt này dùng tìm kiếm từ khóa." : "Chỉ mục ngữ nghĩa còn thiếu.";
        message.append(element("p", [summary, status.search_notice].filter(Boolean).join(" "), "cache-note"));
    }
    if (status.indexing_documents?.length) {
        message.append(element("p", `Chỉ mục ngữ nghĩa chưa hoàn tất: ${status.indexing_documents.join(", ")}.`, "cache-note"));
    }
    if (status.duplicate_documents?.length) {
        message.append(element("p", `Dùng lại nội dung đã có: ${status.duplicate_documents.join(", ")}.`, "cache-note"));
    }
    let sourcePanel = message;
    if (status.evidence) {
        const evidence = status.evidence;
        sourcePanel = element("details", "", "source evidence");
        const label = evidence.status === "sufficient" ? "Đủ" : "Thiếu";
        const relevance = { high: "Cao", medium: "Trung bình", low: "Thấp", undetermined: "Chưa xác định" };
        sourcePanel.append(element("summary", `Bằng chứng: ${label}`),
            element("p", `Mức độ liên quan: ${relevance[evidence.relevance] ?? relevance.undetermined}`));
        const findings = element("ul");
        const labels = { supported: "Có căn cứ", missing: "Thiếu căn cứ", partial: "Có căn cứ một phần",
            conflict: "Nguồn mâu thuẫn" };
        for (const item of evidence.findings) {
            findings.append(element("li", `${labels[item.status]} · ${item.requirement} — ${item.reason}`));
        }
        sourcePanel.append(findings);
        message.append(sourcePanel);
    }
    for (const [index, source] of sources.entries()) {
        const details = element("details", "", "source");
        details.open = !status.evidence;
        const page = source.page ? ` · ${pageLabel(source)}` : "";
        const origin = source.memory_id ? "Memory" : "Nguồn";
        const revision = source.document_revision ? ` · Bản ${source.document_revision}` : "";
        const position = source.table_number ? ` · Bảng ${source.table_number}, dòng ${source.row_number}` : "";
        details.append(element("summary", `[${index+1}] ${origin} · ${source.filename}${page}${position}${revision}`),
            element("p", source.quote || source.excerpt));
        sourcePanel.append(details);
    }
    $("#welcome").hidden = true;
    messages.append(message);
    return message;
}

async function api(path, options) {
    let response;
    const headers = new Headers(options?.headers);
    if (options?.method && !["GET", "HEAD"].includes(options.method.toUpperCase())) {
        headers.set("X-ChatBox-Request", "1");
    }
    try {
        response = await fetch(`/api${path}`, { ...options, headers, cache: "no-store",
            signal: path.startsWith("/auth/") ? undefined : accountRequests.signal });
    } catch {
        throw new Error("Không kết nối được với FastAPI.");
    }
    if (response.status === 401 && currentUser && path !== "/auth/login") {
        endAccountSession();
    }
    if (response.status === 204) return;
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
        const detail = typeof data?.detail === "string" ? data.detail : data?.detail?.[0]?.msg;
        const error = new Error(detail || "Không xử lý được yêu cầu. Hãy thử lại.");
        error.status = response.status;
        error.code = data?.code;
        throw error;
    }
    return data;
}

function jsonOptions(method, data) {
    return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
}

function syncControls() {
    const pending = pendingTurns.get(active?.id);
    newButton.disabled = busy;
    memoryButton.disabled = busy;
    rulesButton.disabled = busy;
    for (const selector of ["#rename-conversation", "#delete-conversation", "#attach-file", "#question",
        "#answer-mode", "#answer-depth", "#send-button"]) {
        $(selector).disabled = busy || !active || Boolean(pending);
    }
    for (const button of document.querySelectorAll("#conversation-list button, #pending-files button, #pinned-files button, #memory-view button, #rules-view button")) {
        button.disabled = busy || reprocessing.has(button.dataset.reprocessId)
            || (Boolean(pending) && button.closest("#pending-files, #pinned-files") !== null)
            || (button.id === "clear-memory" && !$("#memory-list button"));
    }
}

async function runAction(action, status = "") {
    if (busy) return;
    busy = true;
    chatError.textContent = "";
    memoryFeedback.textContent = "";
    waiting.textContent = status;
    syncControls();
    try {
        await action();
    } catch (error) {
        (!rulesView.hidden ? rulesFeedback : memoryView.hidden ? chatError : memoryFeedback).textContent = error.message;
    } finally {
        busy = false;
        waiting.textContent = pendingTurns.has(active?.id) ? pendingTurns.get(active.id).status : "";
        syncControls();
    }
}

function toggleSidebar(open) {
    document.body.toggleAttribute("data-sidebar-open", open);
    $("#sidebar-backdrop").hidden = !open;
    $("#menu-toggle").setAttribute("aria-expanded", String(open));
    $("#menu-toggle").setAttribute("aria-label", open ? "Đóng thanh bên" : "Mở thanh bên");
}

function renderConversations() {
    historyList.replaceChildren();
    for (const item of conversations) {
        const row = element("li");
        const button = element("button", item.title, "conversation-item");
        button.type = "button";
        button.title = item.title;
        if (!chatView.hidden && active?.id === item.id) button.setAttribute("aria-current", "true");
        button.addEventListener("click", () => runAction(() => openConversation(item.id)));
        row.append(button);
        historyList.append(row);
    }
}

const MB = 1024 * 1024;
function batchError(files) {
    if (files.length > 50) return "Chọn tối đa 50 tệp mỗi lần.";
    if (files.some(file => !/\.(md|pdf|docx?)$/i.test(file.name) || file.size > 5 * MB)) {
        return "Chọn tệp .md, .pdf, .doc hoặc .docx, tối đa 5 MB mỗi tệp.";
    }
    if (files.reduce((sum, file) => sum + file.size, 0) > 100 * MB) return "Tổng dung lượng tối đa 100 MB.";
    return "";
}

async function savePins(ids) {
    if (!active || pendingTurns.has(active.id)) throw new Error("Hãy chờ lượt trả lời hiện tại hoàn tất.");
    const target = active;
    target.pins = await api(`/conversations/${target.id}/pins`, jsonOptions("PUT", {document_ids: ids}));
    if (active === target) renderPins();
}

function renderPins() {
    const area = $("#pinned-files");
    area.replaceChildren();
    const pins = active?.pins || [];
    if (!pins.length) return;
    const clear = element("button", "Bỏ ghim tất cả", "quiet");
    clear.type = "button";
    clear.onclick = () => runAction(() => savePins([]));
    area.append(element("span", "Đang ghim", "cache-note"), ...pins.map(file => fileCard(file, () =>
        runAction(() => savePins(pins.filter(p => p !== file).map(p => p.document_id))))), clear);
}

function renderAttachments() {
    const info = $("#batch-info");
    info.hidden = !attachments.length;
    const size = attachments.reduce((sum, file) => sum + (file.local?.size || 0), 0);
    info.textContent = attachments.length ? `${attachments.length}/50 tệp · ${(size / MB).toFixed(2)}/100 MB` : "";
    $("#pending-files").replaceChildren(...attachments.map((file, index) => fileCard(file, () => {
        attachments.splice(index, 1);
        renderAttachments();
    })));
}

function addAttachments(files) {
    const selected = [...attachments];
    for (const file of files) {
        if (!selected.some((current) => current.filename === file.filename && current.byte_size === file.byte_size
            && current.local?.lastModified === file.local.lastModified)) {
            selected.push(file);
        }
    }
    chatError.textContent = batchError(selected.map(file => file.local || {name: file.filename, size: 0}));
    if (chatError.textContent) return;
    attachments = selected;
    renderAttachments();
}

async function openConversation(id) {
    const same = active?.id === id;
    const pendingAtLoad = pendingTurns.get(id);
    let loaded = id ? await api(`/conversations/${id}`) : null;
    if (pendingAtLoad && !pendingTurns.has(id)) loaded = await api(`/conversations/${id}`);
    active = loaded;
    renderPins();
    const url = new URL(location.href);
    if (active) url.searchParams.set("conversation", active.id);
    else url.searchParams.delete("conversation");
    history.replaceState(null, "", url);
    chatView.hidden = false;
    memoryView.hidden = true;
    rulesView.hidden = true;
    memoryButton.removeAttribute("aria-current");
    rulesButton.removeAttribute("aria-current");
    $("#conversation-actions").hidden = false;
    $("#conversation-title").textContent = active?.title ?? "Chatbox";
    if (!same) {
        questionInput.value = "";
        attachments = [];
        renderAttachments();
    }
    messages.replaceChildren();
    $("#welcome").hidden = false;
    for (const message of active?.messages ?? []) {
        appendMessage(message.role, message.content, message.sources, message.attachments, false, message.read_documents, message);
    }
    const pending = pendingTurns.get(active?.id);
    if (pending) pending.node = appendMessage("user", pending.question, [], pending.files);
    conversation.scrollTop = conversation.scrollHeight;
    renderConversations();
    toggleSidebar(false);
}

async function createConversation() {
    const item = await api("/conversations", jsonOptions("POST", {}));
    conversations.unshift(item);
    await openConversation(item.id);
}

questionInput.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.shiftKey || event.isComposing || event.keyCode === 229) return;
    event.preventDefault();
    if (!event.repeat && !questionInput.disabled) form.requestSubmit();
});

form.addEventListener("submit", async (event) => {
    event.preventDefault();
    const question = questionInput.value.trim();
    if (!active || (!question && !attachments.length)) {
        chatError.textContent = "Nhập câu hỏi hoặc đính kèm tệp.";
        return;
    }
    const id = active.id;
    if (busy || pendingTurns.has(id)) return;
    const formData = new FormData();
    formData.set("question", question);
    formData.set("mode", modeInput.value);
    const depth = $("#answer-depth");
    if (depth.value !== "normal" || depth.dataset.changed) formData.set("depth", depth.value);
    for (const file of attachments) {
        if (file.local) formData.append("files", file.local);
        else formData.append("document_ids", file.document_id);
    }
    const pending = {
        question: question || "Đọc tài liệu đính kèm.",
        files: attachments.map(({ filename, byte_size }) => ({ filename, byte_size })),
        status: attachments.length ? `Đang xử lý ${attachments.length} tệp và tin nhắn…` : "Đang xử lý tin nhắn…",
    };
    pending.node = appendMessage("user", pending.question, [], pending.files);
    pendingTurns.set(id, pending);
    waiting.textContent = pending.status;
    chatError.textContent = "";
    syncControls();
    conversation.scrollTop = conversation.scrollHeight;
    try {
        const reply = await api(`/conversations/${id}/turns`, { method: "POST", body: formData });
        if (active?.id === id && !chatView.hidden) {
            pending.node.remove();
            appendMessage("user", pending.question, [], reply.attachments);
            appendMessage("assistant", reply.answer, reply.sources, [], reply.cached, reply.read_documents, reply);
            questionInput.value = "";
            attachments = [];
            renderAttachments();
            conversation.scrollTop = conversation.scrollHeight;
        }
    } catch (error) {
        if (active?.id === id && !chatView.hidden) {
            pending.node.remove();
            $("#welcome").hidden = messages.childElementCount > 0;
            chatError.textContent = error.code === "document_name_conflict"
                ? "Tên tệp đã có. Mở Memory → Tài liệu để chọn cập nhật hoặc tạo tài liệu độc lập."
                : error.message;
        }
    } finally {
        pendingTurns.delete(id);
        syncControls();
        if (active?.id === id && !chatView.hidden) {
            waiting.textContent = "";
            if (!busy) questionInput.focus();
        }
    }
});

$("#attach-file").addEventListener("click", () => documentInput.click());
documentInput.addEventListener("change", () => {
    chatError.textContent = "";
    addAttachments(Array.from(documentInput.files, (local) => ({ local, filename: local.name, byte_size: local.size })));
    documentInput.value = "";
});
$("#menu-toggle").addEventListener("click", () => toggleSidebar(!document.body.hasAttribute("data-sidebar-open")));
$("#sidebar-backdrop").addEventListener("click", () => toggleSidebar(false));
$("#answer-depth").addEventListener("change", event => { event.target.dataset.changed = "1"; });
newButton.addEventListener("click", () => runAction(createConversation));

$("#rename-conversation").addEventListener("click", () => {
    const title = window.prompt("Tên cuộc trò chuyện", active.title)?.trim();
    if (!title || title === active.title) return;
    runAction(async () => {
        const updated = await api(`/conversations/${active.id}`, jsonOptions("PATCH", { title }));
        active.title = updated.title;
        conversations = conversations.map((item) => item.id === updated.id ? updated : item);
        $("#conversation-title").textContent = updated.title;
        renderConversations();
    });
});

$("#delete-conversation").addEventListener("click", () => {
    if (!window.confirm(`Xóa cuộc trò chuyện “${active.title}” và lịch sử của nó?`)) return;
    runAction(async () => {
        await api(`/conversations/${active.id}`, { method: "DELETE" });
        conversations = conversations.filter((item) => item.id !== active.id);
        await openConversation(conversations[0]?.id);
    });
});

function memoryMetadata(item) {
    const kind = item.kind === "document" ? "Tài liệu" : "Ghi chú hội thoại";
    const date = new Date(item.created_at.replace(" ", "T") + "Z");
    const labels = { ready: "Đã lập chỉ mục", indexing: "Đang lập chỉ mục", pending: "Chờ lập chỉ mục",
        unavailable: "Chỉ mục không khả dụng", needs_review: "Chỉ mục bị vô hiệu hóa" };
    const snapshot = { ready: "JSON đã xuất", error: "Lỗi xuất JSON", pending: "JSON chờ đồng bộ" };
    const content = item.status === "needs_review" ? "Nội dung cần kiểm tra" : "Đã học";
    return [kind, content, date.toLocaleString("vi-VN"), `${item.chunk_count ?? item.chunks?.length ?? 0} đoạn`,
        labels[item.index_status], snapshot[item.snapshot_status], item.metadata?.domain, item.metadata?.topics?.join(", "),
        item.metadata?.document_type, item.metadata?.keywords?.join(", ")].filter(Boolean).join(" · ");
}

function renderIndexDetails(panel, item) {
    const fields = [];
    if (item.kind === "document") {
        fields.push(["Lĩnh vực", item.metadata?.domain], ["Chủ đề", item.metadata?.topics?.join(", ")],
            ["Loại tài liệu", item.metadata?.document_type], ["Từ khóa", item.metadata?.keywords?.join(", ")]);
    }
    if (item.total_chunks) fields.push(["Chỉ mục ngữ nghĩa", `${item.indexed_chunks}/${item.total_chunks} đoạn · ChromaDB`]);
    const details = element("dl", "", "memory-meta");
    for (const [label, value] of fields) {
        details.append(element("dt", label), element("dd", value || (item.metadata ? "Chưa xác định" : "Chờ phân loại")));
    }
    panel.replaceChildren(details);
    for (const message of [item.index_error, item.classification_error].filter(Boolean)) {
        panel.append(element("p", message, "feedback"));
    }
}

function pageLabel(item) {
    return item.page_end > item.page ? `Trang ${item.page}–${item.page_end}` : `Trang ${item.page}`;
}

function disclosure(title, key, className = "memory-part") {
    const panel = element("details", "", className);
    panel.dataset.memorySection = key;
    panel.append(element("summary", title));
    return panel;
}

function memoryText(text) {
    const view = element("pre", text, "document-text");
    view.tabIndex = 0;
    return view;
}

function loadMemoryData(panel, path, format) {
    const view = memoryText("");
    panel.append(view);
    panel.addEventListener("toggle", async () => {
        if (!panel.open || panel.dataset.loading === "true" || panel.dataset.loaded === "true") return;
        panel.dataset.loading = "true";
        view.textContent = "Đang tải…";
        try {
            view.textContent = format(await api(path));
            panel.dataset.loaded = "true";
        } catch (error) {
            view.textContent = error.message;
        } finally {
            delete panel.dataset.loading;
        }
    });
}

async function showMemoryItem(id, refresh = false) {
    const item = await api(`/memory/${id}`);
    const detail = $("#memory-detail");
    if (refresh && (memoryView.hidden || detail.dataset.memoryId !== String(id))) return;
    const open = refresh ? new Set([...detail.querySelectorAll("details[open][data-memory-section]")]
        .map((panel) => panel.dataset.memorySection)) : new Set();
    detail.dataset.memoryId = String(id);
    detail.dataset.snapshotState = `${item.snapshot_revision}:${item.snapshot_status}:${item.snapshot_retry_at ?? ""}`;
    const remove = element("button", "Xóa mục này", "quiet danger");
    remove.type = "button";
    remove.addEventListener("click", () => {
        if (window.confirm(`Xóa Memory từ “${item.source}”?`)) {
            runAction(async () => {
                await api(`/memory/${id}`, { method: "DELETE" });
                await renderMemory();
            });
        }
    });
    detail.replaceChildren(element("h3", item.source), element("p", memoryMetadata(item), "memory-meta"), remove);
    const indexDetails = element("section", "", "memory-index-details");
    renderIndexDetails(indexDetails, item);
    detail.append(indexDetails);
    if (item.can_reprocess) {
        const retry = element("button", "Xử lý lại tài liệu", "quiet");
        retry.type = "button";
        retry.dataset.reprocessId = String(id);
        retry.disabled = busy || reprocessing.has(retry.dataset.reprocessId);
        retry.addEventListener("click", async () => {
            reprocessing.add(retry.dataset.reprocessId);
            syncControls();
            memoryFeedback.textContent = "Đang đọc lại tệp gốc…";
            try {
                const result = await api(`/memory/${id}/reprocess`, { method: "POST" });
                const row = $("#memory-list").querySelector(`[data-id="${id}"] .memory-meta`);
                if (row) row.textContent = memoryMetadata(result);
                if (!memoryView.hidden && detail.dataset.memoryId === String(id)) {
                    await showMemoryItem(id);
                    memoryFeedback.textContent = result.status === "learned"
                        ? (result.index_status === "ready" ? "Đã xử lý lại tài liệu." : "Đã đọc lại tài liệu. Chỉ mục ngữ nghĩa đang cập nhật.")
                        : "Giữ bản trích xuất cũ. Tài liệu cần kiểm tra.";
                }
            } catch (error) {
                if (!memoryView.hidden) memoryFeedback.textContent = error.message;
            } finally {
                reprocessing.delete(retry.dataset.reprocessId);
                syncControls();
            }
        });
        detail.append(retry);
    }
    if (item.review_reason) detail.append(element("p", item.review_reason, "memory-meta"));
    const original = disclosure("Tệp gốc và vị trí lưu", "original");
    for (const document of item.documents) {
        const link = element("a", document.filename);
        link.href = document.url;
        const row = element("p");
        row.append(link, element("span", ` · Bản ${document.revision} · ${document.byte_size} byte`));
        original.append(row);
    }
    if (!item.documents.length) original.append(element("p", "Mục này không có tệp gốc.", "memory-meta"));
    for (const [label, path] of Object.entries({ SQLite: item.storage.sqlite, ChromaDB: item.storage.chroma,
        "JSON snapshot": item.storage.snapshots })) {
        original.append(element("p", `${label} · ${path}`, "memory-meta"));
    }
    detail.append(original);
    const extraction = disclosure("Văn bản trích xuất và kiểm tra OCR", "extraction");
    if (item.extraction_method) {
        extraction.append(element("p", `Phương pháp · ${item.extraction_method}`, "memory-meta"));
    }
    for (const [label, pages] of [["Bản trích xuất đã lưu", item.pages], ["Lần xử lý cần kiểm tra", item.review_pages]]) {
        if (!pages?.length) continue;
        extraction.append(element("p", label, "memory-meta"));
        const methods = element("ul");
        for (const page of pages) {
            const note = page.warning || page.layout_warning;
            const tables = page.tables ? ` · ${page.tables} bảng` : "";
            const status = page.status === "blank" ? "Trống" : page.warning ? "Cần kiểm tra" : "Đạt kiểm tra tự động";
            methods.append(element("li", `Trang ${page.page} · ${page.method} · ${status}${tables}${note ? ` · ${note}` : ""}`));
        }
        extraction.append(methods);
    }
    if (item.extracted_text !== null) extraction.append(memoryText(item.extracted_text));
    else extraction.append(element("p", "Không có văn bản trích xuất từ tệp.", "memory-meta"));
    detail.append(extraction);
    const chunks = disclosure(`Đoạn kiến thức (${item.chunks.length})`, "chunks");
    for (const chunk of item.chunks) {
        const page = chunk.page ? ` · ${pageLabel(chunk)}` : "";
        const panel = disclosure(`Đoạn ${chunk.order} · ID ${chunk.id}${page}`, `chunk-${chunk.id}`, "source");
        if (chunk.context) panel.append(element("p", chunk.context, "memory-meta"));
        if (chunk.original_url) {
            const link = element("a", "Tệp gốc", "memory-meta");
            link.href = chunk.original_url;
            panel.append(link);
        }
        panel.append(memoryText(chunk.text));
        if (chunk.embedding) {
            const info = chunk.embedding;
            const vector = disclosure("Embedding và giá trị vector", `vector-${chunk.id}`, "source");
            vector.append(element("p", [info.model_version, info.dimensions && `${info.dimensions} chiều`,
                `ID ChromaDB · ${info.vector_id}`, `SHA-256 đầu vào · ${info.input_sha256}`].filter(Boolean).join("\n"),
                "embedding-info"));
            loadMemoryData(vector, `/memory/${id}/chunks/${chunk.id}/embedding`,
                (result) => JSON.stringify(result.vector, null, 2));
            panel.append(vector);
        } else panel.append(element("p", "Chưa có liên kết vector.", "memory-meta"));
        chunks.append(panel);
    }
    detail.append(chunks);
    const snapshot = disclosure("JSON snapshot", "snapshot");
    if (item.snapshot_status === "ready") {
        const path = `/memory/${id}/snapshot`;
        const link = element("a", "Mở JSON trong thẻ mới");
        link.href = `/api${path}`;
        link.target = "_blank";
        link.rel = "noopener";
        snapshot.append(link, element("p", item.snapshot_path, "memory-meta"));
        loadMemoryData(snapshot, path, (result) => JSON.stringify(result, null, 2));
    } else {
        snapshot.append(element("p", item.snapshot_error || "Đang chờ đồng bộ bản xuất hiện hành.", "memory-meta"));
        if (item.snapshot_retry_at) {
            const retryTime = new Date(item.snapshot_retry_at * 1000).toLocaleTimeString("vi-VN");
            snapshot.append(element("p", `Thử lại tự động từ ${retryTime} · Lần lỗi ${item.snapshot_attempts}`, "memory-meta"));
        }
        if (item.snapshot_status === "error") {
            const retry = element("button", "Thử xuất lại JSON", "quiet");
            retry.type = "button";
            retry.addEventListener("click", () => runAction(async () => {
                await api(`/memory/${id}/snapshot`, { method: "POST" });
                await showMemoryItem(id, true);
            }));
            snapshot.append(retry);
        }
    }
    detail.append(snapshot);
    for (const panel of detail.querySelectorAll("details[data-memory-section]")) {
        if (open.has(panel.dataset.memorySection)) panel.open = true;
    }
    for (const button of $("#memory-list").querySelectorAll("button")) {
        button.setAttribute("aria-current", String(button.dataset.id === String(id)));
    }
}

setInterval(async () => {
    if (memoryView.hidden || busy) return;
    const query = memoryQuery;
    try {
        const items = await api(`/memory?q=${encodeURIComponent(query)}`);
        if (memoryView.hidden || busy || query !== memoryQuery) return;
        const detail = $("#memory-detail");
        const visibleIds = [...$("#memory-list").querySelectorAll("[data-id]")].map((row) => row.dataset.id);
        if (visibleIds.join(",") !== items.map((item) => item.id).join(",")) {
            await renderMemory(items, detail.dataset.memoryId);
            return;
        }
        for (const item of items) {
            const row = $("#memory-list").querySelector(`[data-id="${item.id}"] .memory-meta`);
            if (row) row.textContent = memoryMetadata(item);
            if (detail.dataset.memoryId === String(item.id)) {
                detail.querySelector(":scope > .memory-meta").textContent = memoryMetadata(item);
                renderIndexDetails(detail.querySelector(".memory-index-details"), item);
                if (detail.dataset.snapshotState !== `${item.snapshot_revision}:${item.snapshot_status}:${item.snapshot_retry_at ?? ""}`) {
                    const snapshot = detail.querySelector('[data-memory-section="snapshot"]');
                    if (snapshot) {
                        snapshot.querySelector("a")?.remove();
                        const previous = snapshot.querySelector("pre");
                        if (previous) previous.textContent = "Đang cập nhật JSON snapshot…";
                    }
                    await showMemoryItem(item.id, true);
                }
            }
        }
    } catch (error) {
        if (!memoryView.hidden) memoryFeedback.textContent = error.message;
    }
}, 3000);

async function renderMemory(items, selectedId) {
    const list = $("#memory-list");
    if (!items) {
        const query = $("#memory-search").value.trim();
        items = await api(`/memory?q=${encodeURIComponent(query)}`);
        memoryQuery = query;
    }
    list.replaceChildren();
    const detail = $("#memory-detail");
    const selected = items.find((item) => String(item.id) === selectedId);
    if (!selected) {
        detail.replaceChildren();
        delete detail.dataset.memoryId;
    }
    $("#clear-memory").hidden = memoryQuery.length > 0;
    if (!items.length) {
        list.textContent = memoryQuery ? "Không tìm thấy mục phù hợp." : "Memory chưa có kiến thức.";
        syncControls();
        return;
    }
    for (const item of items) {
        const button = element("button", item.source, "memory-item");
        button.type = "button";
        button.dataset.id = item.id;
        button.append(element("span", memoryMetadata(item), "memory-meta"));
        button.addEventListener("click", () => runAction(() => showMemoryItem(item.id)));
        list.append(button);
    }
    await showMemoryItem((selected || items[0]).id, Boolean(selected));
    syncControls();
}

function documentFileData(file, document, independent) {
    const data = new FormData();
    data.set("document", file);
    if (document) data.set("expected_revision", document.revision);
    if (independent) data.set("independent", "true");
    return data;
}

async function updateLibrary(file, document, independent = false) {
    const status = $("#document-library-status");
    status.textContent = document ? "Đang chuẩn bị và lập chỉ mục bản thay thế…" : "Đang tải tài liệu…";
    $("#document-name-conflict").replaceChildren();
    try {
        const result = await api(document ? `/documents/${document.id}` : "/documents", {
            method: document ? "PUT" : "POST", body: documentFileData(file, document, independent),
        });
        await renderDocumentLibrary();
        await renderMemory();
        status.textContent = {
            duplicate: `Nội dung đã có trong “${result.filename}”.`,
            unchanged: "Nội dung không đổi.",
            created: `Đã tải “${result.filename}”.`,
            replaced: `Đã cập nhật “${result.filename}” lên bản ${result.revision}.`,
        }[result.operation];
        if (result.extraction_warning) status.textContent += ` ${result.extraction_warning}`;
        $("#document-library-form").reset();
    } catch (error) {
        status.textContent = error.code === "document_name_conflict"
            ? "Tên tệp đã có. Chọn tài liệu để cập nhật hoặc tạo tài liệu độc lập."
            : error.message;
        if (error.code === "document_name_conflict") {
            const candidates = (await api("/documents")).filter((item) =>
                item.filename.toLowerCase() === file.name.toLowerCase());
            const select = element("select");
            select.setAttribute("aria-label", "Tài liệu cần thay thế");
            select.append(new Option("Chọn tài liệu", ""), ...candidates.map((item) =>
                new Option(`${item.filename} · Bản ${item.revision} · #${item.id}`, item.id)));
            const replace = element("button", "Cập nhật tài liệu đã chọn", "quiet");
            replace.type = "button";
            replace.addEventListener("click", () => {
                const target = candidates.find((item) => String(item.id) === select.value);
                if (target && window.confirm("Phiên bản cũ sẽ bị xóa sau khi cập nhật thành công.")) {
                    runAction(() => updateLibrary(file, target));
                }
            });
            const create = element("button", "Tạo tài liệu độc lập", "quiet");
            create.type = "button";
            create.addEventListener("click", () => runAction(() => updateLibrary(file, null, true)));
            $("#document-name-conflict").append(select, replace, create);
        }
    }
}

let progressTimer;
async function refreshAnalysis() {
    clearTimeout(progressTimer);
    if (memoryView.hidden || accountRequests.signal.aborted) return;
    const reports = await api("/document-analysis");
    let pending = false;
    for (const report of reports) {
        const label = document.getElementById(`analysis-${report.id}-${report.revision}`);
        if (!label) continue;
        const state = {pending: "Đang chờ phân tích", ready: "Đã phân tích", error: "Tạm dừng",
            review: "Cần kiểm tra", inactive: "Chưa học vào Memory"};
        const parts = [report.done && report.state === "pending" ? "Đang phân tích" : state[report.state]];
        if (report.total) parts.push(`${report.done}/${report.total} đoạn`);
        if (report.pages) parts.push(`${report.ok}/${report.pages} trang đạt kiểm tra`);
        label.textContent = parts.join(" · ");
        for (const warning of [report.error, ...report.warnings].filter(Boolean)) {
            label.append(element("div", warning));
        }
        if (report.state === "error") {
            const retry = element("button", "Phân tích lại phần còn thiếu", "quiet");
            retry.type = "button";
            retry.onclick = () => runAction(async () => {
                await api(`/document-analysis/${report.id}/retry`, {method: "POST"});
                await refreshAnalysis();
            });
            label.append(retry);
        }
        pending ||= report.state === "pending";
    }
    clearTimeout(progressTimer);
    if (pending) progressTimer = setTimeout(() => refreshAnalysis().catch(error => {
        memoryFeedback.textContent = error.message;
    }), 3000);
}

async function renderDocumentLibrary() {
    const documents = await api("/documents");
    $("#document-library").replaceChildren(...documents.map((document) => {
        const row = element("li");
        const link = element("a", document.filename);
        link.href = `/api/attachments/${document.id}`;
        const replacement = element("input");
        replacement.type = "file";
        replacement.accept = ".md,.pdf,.doc,.docx";
        replacement.hidden = true;
        const replace = element("button", "Thay thế", "quiet");
        replace.type = "button";
        replace.addEventListener("click", () => replacement.click());
        replacement.addEventListener("change", () => {
            const file = replacement.files[0];
            replacement.value = "";
            if (file && window.confirm("Phiên bản cũ sẽ bị xóa sau khi cập nhật thành công.")) {
                runAction(() => updateLibrary(file, document));
            }
        });
        const remove = element("button", "Xóa tài liệu", "quiet danger");
        remove.type = "button";
        remove.addEventListener("click", () => {
            if (!window.confirm("Xóa tài liệu này sẽ đồng thời xóa kiến thức được học từ tài liệu. Hành động này không thể hoàn tác.")) return;
            runAction(async () => {
                await api(`/documents/${document.id}`, { method: "DELETE" });
                $("#document-name-conflict").replaceChildren();
                await renderDocumentLibrary();
                await renderMemory();
                $("#document-library-status").textContent = `Đã xóa “${document.filename}”.`;
            });
        });
        const use = element("button", "Dùng trong chat", "quiet");
        const pin = element("button", "Ghim vào hội thoại", "quiet");
        pin.type = "button";
        pin.onclick = () => runAction(async () => {
            if (active) await openConversation(active.id);
            else await createConversation();
            const ids = new Set(active.pins.map(file => file.document_id));
            ids.add(document.id);
            if (ids.size > 50) throw new Error("Chỉ ghim tối đa 50 tài liệu.");
            await savePins([...ids]);
            questionInput.focus();
        });
        use.type = "button";
        use.onclick = () => runAction(async () => {
            if (active) await openConversation(active.id);
            else await createConversation();
            if (attachments.some(file => file.document_id === document.id)) return;
            if (attachments.length >= 50) {
                chatError.textContent = "Mỗi tin nhắn đính kèm tối đa 50 tệp.";
                return;
            }
            attachments.push({filename: document.filename, document_id: document.id, byte_size: document.byte_size});
            renderAttachments();
            questionInput.focus();
        });
        const progress = element("div", "", "analysis-progress");
        progress.id = `analysis-${document.id}-${document.revision}`;
        row.append(link, element("span", ` · Bản ${document.revision} `), use, pin, replace, replacement, remove, progress);
        return row;
    }));
    await refreshAnalysis();
}

async function uploadLibraryBatch(files) {
    const status = $("#document-library-status");
    status.textContent = batchError(files);
    if (status.textContent) return;
    if (files.length === 1) return updateLibrary(files[0]);
    const signal = accountRequests.signal;
    const notes = [];
    let saved = 0, duplicates = 0;
    $("#document-name-conflict").replaceChildren();
    for (const [index, file] of files.entries()) {
        if (signal.aborted) return;
        status.textContent = `Đang xử lý ${index + 1}/${files.length} · ${file.name}`;
        try {
            const result = await api("/documents", {method: "POST", body: documentFileData(file)});
            if (result.operation === "duplicate") duplicates++;
            else saved++;
            if (result.extraction_warning) notes.push(`${file.name}: ${result.extraction_warning}`);
        } catch (error) {
            const reason = error.code === "document_name_conflict"
                ? "Trùng tên. Tải riêng tệp này để chọn cách cập nhật." : error.message;
            notes.push(`${file.name}: ${reason}`);
            if (!error.status || error.status === 401) break;
        }
    }
    if (signal.aborted) return;
    const remaining = files.length - saved - duplicates;
    status.textContent = [`Đã thêm ${saved} tệp · Trùng nội dung ${duplicates} · Chưa tải ${remaining}`, ...notes].join("\n");
    if (!remaining) $("#document-library-form").reset();
    await renderDocumentLibrary();
    await renderMemory();
}

$("#document-library-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const files = Array.from($("#library-file").files);
    if (files.length) runAction(() => uploadLibraryBatch(files));
});

memoryButton.addEventListener("click", () => runAction(async () => {
    if (!memoryView.hidden) {
        await openConversation(active?.id);
        return;
    }
    memoryView.hidden = false;
    rulesView.hidden = true;
    rulesButton.removeAttribute("aria-current");
    chatView.hidden = true;
    $("#conversation-actions").hidden = true;
    $("#conversation-title").textContent = "Memory";
    memoryButton.setAttribute("aria-current", "page");
    renderConversations();
    toggleSidebar(false);
    try {
        await api("/developer/status");
        $("#developer-inspector").hidden = false;
    } catch {
        $("#developer-inspector").hidden = true;
    }
    await renderDocumentLibrary();
    await renderMemory();
}));

const developerPageSize = 20;
let developerOffset = 0;
let developerNext = null;
let developerRequest = 0;

const evidenceStages = {
    keyword: "Tìm kiếm từ khóa · BM25", keyword_match: "Kết quả FTS gốc", vector_query: "Khoảng cách vector",
    semantic: "Tìm kiếm ngữ nghĩa · Cosine", semantic_limit: "Giới hạn Top-K",
    fusion_filter: "Điều kiện ghép hạng", fusion: "Xếp hạng kết hợp · Weighted RRF",
    reprioritization: "Thứ tự sau ưu tiên", shortlist_decision: "Quyết định lập shortlist",
    shortlist: "Danh sách bằng chứng · Shortlist", verification: "Kiểm chứng bằng chứng",
    qwen_proposal: "Đề xuất của Qwen", verification_decision: "Quyết định kiểm chứng",
    verification_check: "Điều kiện kiểm chứng", conflict_verification: "Kiểm tra mâu thuẫn",
    verified: "Bằng chứng đã xác minh", aggregation: "Tổng hợp", final_citations: "Trích dẫn cuối cùng",
    fact_decision: "Đối chiếu đối tượng và thuộc tính", duplicate_fact: "Bằng chứng trùng thông tin",
};

const evidenceOverviewStages = ["keyword", "semantic", "fusion", "shortlist", "verification", "final_citations"];
const evidenceReasons = {
    qwen_not_proposed: "Không được Qwen đề xuất",
    backend_accepted: "Được backend xác minh",
    final_citation: "Được sử dụng làm nguồn trả lời",
    duplicate_fact: "Trùng thông tin với bằng chứng khác",
    representative_evidence: "Được chọn làm nguồn đại diện",
    stable_filename_page_chunk_order: "Chọn đại diện theo thứ tự ổn định của tên tệp, trang và chunk",
    verbatim_quote_stable_filename_order: "Câu trích trùng nguyên văn, chọn đại diện theo tên tệp",
    different_values_same_scope_independent_sources: "Các nguồn độc lập nêu giá trị khác nhau trong cùng phạm vi",
    no_independent_value_difference: "Không tìm thấy giá trị khác nhau từ các nguồn độc lập trong nhóm này",
    entity_attribute_match: "Khớp đối tượng và thuộc tính",
    entity_mismatch: "Không đúng đối tượng được hỏi",
    different_named_entity: "Các câu trích được chọn không khớp tên đối tượng",
    attribute_mismatch: "Không đúng thuộc tính được hỏi",
    period_mismatch: "Không khớp thời kỳ được hỏi",
    unverified_value_or_condition: "Bộ kiểm tra trực tiếp chưa xác nhận được giá trị hoặc điều kiện",
    unverified_value_suffix: "Phần diễn giải theo sau số liệu cần kiểm chứng thêm",
    identifier_filter: "Chunk không khớp mã đối tượng",
    invalid_structured_output: "Đề xuất của Qwen sai định dạng",
    candidate_index_out_of_range: "Qwen tham chiếu nguồn ngoài danh sách được gửi",
    quote_not_in_excerpt: "Câu đề xuất không khớp nguyên văn với chunk",
    explicit_time_scope: "Câu trích không đáp ứng mốc thời gian được hỏi",
    duration_scope_mismatch: "Câu trích không xác nhận đúng thời lượng hoặc phạm vi",
    ambiguous_duration_assertions: "Có nhiều phát biểu thời lượng khác nhau trong phạm vi kiểm tra",
    no_verified_quotes: "Lần kiểm tra chưa tìm được câu trích phù hợp",
    quote_term_coverage: "Các câu trích không đủ bao phủ từ khóa yêu cầu",
    conditional_quote_verification: "Câu trích chưa được xác nhận cho điều kiện đang hỏi",
    focused_quote_verification: "Câu trích chưa được xác nhận cho thuộc tính cụ thể",
    aggregation_removed: "Nguồn không còn trong kết quả sau tổng hợp",
    requirement_scope_or_attribute_missing: "Câu trích không đủ căn cứ cho thuộc tính hoặc phạm vi của vế hỏi",
    keyword_candidate_limit: "Vượt số kết quả từ khóa cho một mục Memory",
    source_needs_review: "Nguồn cần được kiểm tra trước khi truy xuất",
    inactive_source: "Nguồn không còn hoạt động",
    source_scope: "Nguồn nằm ngoài phạm vi tài liệu đang hỏi",
    revision_mismatch: "Phiên bản tài liệu đã thay đổi",
    school_year_scope: "Không khớp năm học được hỏi",
    similarity_threshold: "Điểm cosine dưới ngưỡng",
    invalid_vector_distance: "Khoảng cách vector không hợp lệ",
    semantic_top_k: "Vượt số kết quả ngữ nghĩa Top-K",
    relative_similarity_window: "Nằm ngoài khoảng điểm ngữ nghĩa giữ lại để ghép hạng",
    lexical_overlap: "Không đủ từ khóa chung để tham gia ghép hạng",
    lexical_fusion_limit: "Vượt số kết quả từ khóa được xét khi ghép hạng",
    deduplication: "Chunk trùng với một ứng viên đã giữ",
    shortlist_limit: "Vượt giới hạn shortlist",
    keyword_source_group_limit: "Bị lược khi giữ nguồn đại diện theo nhóm",
    keyword_shortlist_overlap: "Không đủ từ khóa chung để vào shortlist",
};
const shortlistExclusions = new Set(["deduplication", "shortlist_limit", "keyword_source_group_limit",
    "keyword_shortlist_overlap", "school_year_scope"]);
const directEvidenceAttempts = new Set(["backend_facts", "direct_duration"]);
const evidenceReason = (code) => evidenceReasons[code] ?? `Mã xử lý: ${code}`;
function evidenceScore(value) {
    if (value == null) return "—";
    if (value !== 0 && Math.abs(value) < 0.001) return value.toExponential(4);
    return Number(value.toPrecision(6)).toString();
}

function skippedSemanticSearch(turn, records) {
    const outcomes = (turn.debug.events ?? []).filter((event) => event.stage === "semantic");
    return !records.some((record) => record.stage === "semantic") &&
        outcomes.length > 0 && outcomes.every((event) => event.status === "skipped");
}

function evidenceFactPanel(records, shortlistIdentity, truncated) {
    const facts = records.filter((record) => record.stage === "duplicate_fact" ||
        record.stage === "conflict_verification" && record.confirmed);
    const panel = element("section", "", "evidence-facts");
    if (!facts.length) return panel;
    panel.append(element("h4", "Bằng chứng trùng lặp và mâu thuẫn"));
    for (const record of facts) {
        const duplicate = record.stage === "duplicate_fact";
        const box = element("details", "", duplicate ? "evidence-fact" : "evidence-fact evidence-conflict");
        box.open = true;
        box.append(element("summary", duplicate ? "Nhóm thông tin trùng" : "Bằng chứng mâu thuẫn"));
        const scope = [record.entity && `Đối tượng: ${record.entity}`, record.attribute && `Thuộc tính: ${record.attribute}`,
            record.value != null && `Giá trị chuẩn: ${record.value}`, record.unit && `Đơn vị chuẩn: ${record.unit}`,
            record.period?.length && `Thời kỳ: ${record.period.join(", ")}`, record.condition && `Điều kiện: ${record.condition}`]
            .filter(Boolean);
        if (scope.length) box.append(element("p", scope.join(" · ")));
        if (!duplicate && !record.period?.length && !record.condition) {
            box.append(element("p", "Trace không ghi mốc thời gian hoặc điều kiện riêng cho cặp này."));
        }
        if (record.reason) box.append(element("p", evidenceReason(record.reason)));
        if (!duplicate) box.append(element("p", "Điểm truy xuất đo mức liên quan. Độ chính xác của số liệu cần căn cứ vào nguồn và phạm vi áp dụng."));
        const pair = record.pair?.map((source) => `${source.filename} · ${source.literal ?? source.value}`);
        if (pair?.length) box.append(element("p", `Cặp đối chiếu: ${pair.join(" ↔ ")}`));
        const shortlist = shortlistIdentity(record);
        for (const candidate of record.candidates ?? []) {
            const representative = candidate.reason === "representative_evidence";
            const outside = !duplicate && record.reason === "different_values_same_scope_independent_sources" &&
                !truncated && candidate.chunk_id != null && shortlist &&
                !shortlist.has(candidate.chunk_id);
            const label = [candidate.filename, duplicate && (representative ? "Nguồn đại diện" : "Nguồn hỗ trợ"),
                outside && "Ngoài shortlist · pool bổ sung", candidate.literal].filter(Boolean).join(" · ");
            const source = element("div", "", "evidence-fact-source");
            source.append(element("strong", label), element("blockquote", candidate.quote ?? "Chưa có trích dẫn trong trace"));
            if (candidate.value != null && record.unit) source.append(element("small",
                `Giá trị chuẩn: ${candidate.value} ${record.unit}`));
            box.append(source);
        }
        panel.append(box);
    }
    return panel;
}

const ruleVerdicts = {
    match: "Khớp với quy tắc", different: "Không thuộc chủ đề của quy tắc",
    unclear: "Chưa xác định được mức độ liên quan", model_error: "Lỗi mô hình khi đánh giá",
    parse_error: "Không đọc được kết quả đánh giá",
};
const ruleReasons = {
    topic_present: "Có cụm từ trùng với chủ đề",
    model_match: ruleVerdicts.match, model_different: ruleVerdicts.different, model_unclear: ruleVerdicts.unclear,
    model_unavailable: ruleVerdicts.model_error, invalid_verdict: ruleVerdicts.parse_error,
    opaque_filename: "Tên tệp chỉ có ký hiệu và phần mở rộng",
    citation_not_live: "Không xác minh được citation với nguồn hiện hành",
    partial_requirements: "Chỉ một phần yêu cầu được phép xử lý",
    ineligible: "Lượt này không đủ điều kiện tra cache", output_withheld: "Đầu ra có nội dung bị giữ lại",
    quote_missing: "Không có quote đã xác minh để công bố",
    quote_outside_excerpt: "Quote không nằm trong excerpt nguồn",
    unchanged_excerpt: "Excerpt trùng với quote được phép",
    excerpt_limited_to_quote: "Excerpt công bố được giới hạn vào phần trích dẫn được phép",
};
const rulePayloads = {
    question: "Câu hỏi gốc", resolved_question: "Câu hỏi đã giải tham chiếu",
    input_part: "Vế được tách từ câu gốc", question_part: "Yêu cầu xử lý",
    source_requirement: "Yêu cầu nguồn", answer: "Câu trả lời", filtered_answer: "Câu trả lời sau lọc",
    quote: "Quote", quote_sentence: "Câu trong quote", read_documents: "Nội dung đọc nguyên văn",
    clarification: "Câu làm rõ", interpreted_question: "Câu hỏi đã diễn giải",
    evidence_requirement: "Yêu cầu trong kết quả đối chiếu", general_history: "Ngữ cảnh lịch sử",
    citation_filename: "Tên tệp trong citation", attachment_filename: "Tên tệp đính kèm",
    indexing_documents: "Tệp đang lập chỉ mục", duplicate_documents: "Tệp trùng",
    search_notice: "Thông báo truy xuất", verified_scale: "Thang đo đã xác minh",
};
const rulePhases = {
    snapshot: "Nạp quy tắc", input: "Kiểm tra câu hỏi gốc", context: "Kiểm tra ngữ cảnh",
    requirement: "Kiểm tra từng yêu cầu", cache: "Kiểm tra cache",
    output: "Kiểm tra đầu ra", revision: "Đối chiếu revision", final: "Kết quả cuối",
};
const ruleStatuses = {
    allowed: "Được phép", blocked: "Bị chặn bởi quy tắc", partial: "Trả lời một phần",
    unverified: "Chưa xác minh được", failed: "Lỗi trong quá trình kiểm tra",
    no_rules: "Không có quy tắc áp dụng", insufficient: "Không đủ bằng chứng",
    sources_required: "Quy tắc yêu cầu nguồn tài liệu", missing: "Thiếu dữ liệu trace",
    not_run: "Không chạy", not_applicable: "Không áp dụng", no_result: "Không có kết quả",
    retained: "Giữ lại", narrowed: "Đã thu hẹp", filtered: "Đã lọc", refused: "Từ chối",
};

function renderRuleTrace(turn) {
    const panel = element("section", "", "rule-trace");
    panel.append(element("h3", "Dynamic Rules Trace"));
    const evidence = turn.debug?.evidence_trace;
    const records = evidence?.records ?? [];
    const last = (rows, stage) => rows.findLast((row) => row.stage === stage);
    const snapshot = last(records, "rules_snapshot");
    const rows = snapshot ? records.slice(records.lastIndexOf(snapshot)) : records;
    const decisions = rows.filter((row) => row.stage === "rule_evaluation");
    const rules = snapshot?.rules ?? [];
    const activeCount = snapshot?.active_count ?? (snapshot ? rules.length : null);
    const ruleById = new Map(rules.map((rule) => [rule.id, rule]));
    const resolution = last(rows, "rule_context") ?? last(rows, "routing");
    const cache = last(rows, "rule_cache");
    const cacheWrite = last(rows, "rule_cache_write");
    const revisions = records.filter((row) => row.stage === "rule_revision");
    const refusal = last(rows, "rule_outcome");
    const stoppedBeforeContext = refusal?.phase === "input" && !resolution;
    const final = last(rows, "rule_final");
    const outcome = turn.debug?.outcome;
    const truncated = evidence?.truncated || turn.debug?.events_truncated;
    const result = turn.status === "failed" ? "failed" : refusal?.status ??
        (final?.partial ? "partial" : !snapshot || !outcome ? "missing" :
            outcome.origin === "insufficient" || outcome.clarification ? "insufficient" :
            activeCount === 0 ? "no_rules" : outcome.origin === "system" && !last(rows, "rule_output") ? "missing" : "allowed");
    const badge = (status) => element("span", ruleStatuses[status] ?? status, `rule-status rule-status-${status}`);
    const text = (parent, label, value) => parent.append(element("p", `${label} · ${value ?? "Thiếu dữ liệu trace"}`));
    const details = (parent, title) => {
        const node = element("details");
        node.append(element("summary", title));
        parent.append(node);
        return node;
    };
    const active = new Set(decisions.filter((row) => row.verdict === "match").map((row) => row.rule_id));
    for (const row of rows.filter((row) => row.stage === "rule_style")) active.add(row.rule_id);
    if (refusal?.rule_id != null) active.add(refusal.rule_id);
    const requirements = new Map();
    for (const row of rows.filter((row) => row.stage === "rule_requirement")) {
        if (!requirements.has(row.question) || requirements.get(row.question).status === "allowed") {
            requirements.set(row.question, row);
        }
    }
    const counts = [...requirements.values()];
    const output = decisions.filter((row) => row.phase === "output");
    const citations = rows.filter((row) => row.stage === "rule_citation");
    const published = last(rows, "final_citations")?.candidates;

    panel.append(badge(result));
    if (refusal?.reason) text(panel, "Lý do", ruleReasons[refusal.reason] ?? refusal.reason);
    text(panel, "Câu hỏi gốc", turn.question === "" ? "Lượt chỉ đính kèm tệp" : turn.question);
    text(panel, "Câu hỏi hiệu lực", resolution?.question ?? resolution?.effective_question ??
        (stoppedBeforeContext ? "Dừng trước khi giải tham chiếu" : null));
    text(panel, "Đang bật", activeCount);
    text(panel, "Quy tắc ghi nhận đã áp dụng", snapshot ? active.size : null);
    text(panel, "Yêu cầu đã xét", counts.length ? ["allowed", "blocked", "unverified"]
        .map((key) => `${counts.filter((row) => row.status === key).length} ${ruleStatuses[key].toLowerCase()}`).join(" · ")
        : snapshot && !truncated ? "Không có kết quả" : null);
    if (truncated) panel.append(element("p", "Trace bị cắt. Các số đếm chỉ dựa trên bản ghi còn lại.", "evidence-notice"));

    const historical = details(panel, "Snapshot quy tắc tại thời điểm xử lý");
    if (!rules.length) historical.append(element("p", snapshot ? "Không có quy tắc đang bật trong lượt này." : "Thiếu dữ liệu trace."));
    for (const rule of rules) {
        const item = element("div", "", "rule-trace-item");
        item.append(element("strong", rule.original ?? rule.value));
        text(item, "Loại", {block_topic: "Cấm chủ đề", require_sources: "Yêu cầu nguồn", style: "Định dạng"}[rule.kind] ?? rule.kind);
        text(item, "Giá trị", rule.value);
        text(item, "Phạm vi", rule.conversation_id == null ? "Toàn tài khoản" : "Một hội thoại");
        text(item, "Trạng thái", "Đang bật khi xử lý");
        const technical = details(item, "Thông số quy tắc");
        text(technical, "Rule ID / version / revision", [rule.id, rule.version, snapshot.revision].join(" / "));
        text(technical, "Priority", rule.priority);
        if (rule.conversation_id != null) text(technical, "ID hội thoại", rule.conversation_id);
        historical.append(item);
    }

    const pipeline = details(panel, "Quá trình thực thi");
    pipeline.open = true;
    const stageFor = {
        rules_snapshot: "snapshot", rule_requirement: "requirement", rule_context: "context",
        rule_cache: "cache", rule_cache_write: "cache", rule_output: "output", rule_citation: "output",
        rule_fact_group: "output",
        rule_read_documents: "output", rule_revision: "revision", rule_outcome: "final", rule_final: "final",
    };
    const phases = [];
    for (const row of rows) {
        const phase = row.stage === "rule_evaluation" ? row.phase : stageFor[row.stage];
        if (!phase || phase === "final") continue;
        if (phases.at(-1)?.phase !== phase) phases.push({phase, entries: []});
        phases.at(-1).entries.push(row);
    }
    if (outcome || refusal || final || turn.status === "failed") phases.push({phase: "final", entries: []});
    const list = element("ol", "", "rule-trace-pipeline");
    for (const {phase, entries} of phases) {
        const count = entries.filter((row) => row.stage === "rule_evaluation").length;
        const stageStatus = phase === "final" ? ruleStatuses[result] :
            phase === "context" && entries.every((row) => row.status === "not_run") ? "Không chạy" :
            entries.every((row) => row.status === "not_applicable") ? "Không áp dụng" :
            entries.some((row) => row.status === "mismatch") ? "Revision đã thay đổi" :
            entries.some((row) => ["model_error", "parse_error"].includes(row.verdict)) ? "Đã chạy · Có lỗi kiểm tra" :
            count ? `Đã chạy · ${count} quyết định` : "Đã ghi nhận";
        list.append(element("li", `${rulePhases[phase] ?? phase} · ${stageStatus}`));
    }
    pipeline.append(list);
    const skipped = stoppedBeforeContext ? ["context", "cache"] : [];
    if (skipped.length) text(pipeline, "Không chạy", skipped.map((key) => rulePhases[key]).join(" · "));
    const missing = Object.keys(rulePhases).filter((key) => !phases.some(({phase}) => phase === key) && !skipped.includes(key));
    if (missing.length) text(pipeline, truncated ? "Có thể thiếu do trace bị cắt" : "Giai đoạn không có bản ghi",
        missing.map((key) => rulePhases[key]).join(" · "));
    if (turn.debug?.error?.http === 409 || revisions.some((row) => row.status === "mismatch")) {
        pipeline.append(element("p", "Trace ghi nhận xung đột revision hoặc nguồn thay đổi (HTTP 409).", "evidence-notice"));
    }

    const results = details(panel, "Yêu cầu và quyết định");
    const findingStatuses = {
        supported: "Đã xác minh bằng chứng", missing: "Thiếu bằng chứng",
        partial: "Bằng chứng chỉ hỗ trợ một phần", conflict: "Bằng chứng mâu thuẫn",
    };
    for (const [question, row] of requirements) {
        const item = element("div", "", "rule-trace-item");
        item.append(element("strong", question), badge(row.status));
        const requirementDetail = details(item, "Chi tiết yêu cầu");
        text(requirementDetail, "ID trong giai đoạn", row.requirement_index);
        const evidenceRequirement = rows.find((entry) => entry.stage === "requirement" && entry.question === question);
        if (row.status === "allowed" && evidenceRequirement) {
            text(requirementDetail, "Định tuyến", {memory: "Memory", general: "Kiến thức chung", clarify: "Làm rõ"}[evidenceRequirement.route]);
            const results = rows.filter((entry) => entry.stage === "requirement_result" &&
                entry.requirement_id === evidenceRequirement.requirement_id);
            const statuses = new Set(results.flatMap((entry) => entry.findings ?? []).map((finding) => finding.status));
            if (statuses.size) text(requirementDetail, "Đối chiếu bằng chứng",
                [...statuses].map((status) => findingStatuses[status] ?? status).join(" · "));
        }
        results.append(item);
    }
    const controls = element("div", "", "rule-trace-filters");
    const table = element("div", "", "rule-decisions");
    const filters = [
        ["Quy tắc", "rule_id", (key) => ruleById.get(key)?.original ?? ruleById.get(key)?.value ?? key],
        ["Yêu cầu", "question", (key) => key],
        ["Giai đoạn", "phase", (key) => rulePhases[key] ?? key],
        ["Verdict", "verdict", (key) => ruleVerdicts[key] ?? key],
    ].map(([label, key, format]) => {
        const select = element("select");
        select.setAttribute("aria-label", label);
        select.append(new Option(`Tất cả · ${label}`, ""));
        for (const value of new Set(decisions.map((row) => row[key]).filter((value) => value != null))) {
            select.append(new Option(format(value), String(value)));
        }
        controls.append(select);
        return {key, select};
    });
    const filter = () => {
        table.replaceChildren();
        const matches = decisions.filter((row) => filters.every(({key, select}) =>
            !select.value || String(row[key]) === select.value));
        if (!matches.length) table.append(element("p", "Không có quyết định trong phần trace này."));
        for (const row of matches) {
            const item = details(table, `${rulePhases[row.phase] ?? row.phase} · ${rulePayloads[row.payload_type] ?? row.payload_type} · ${ruleVerdicts[row.verdict] ?? row.verdict}`);
            text(item, "Quy tắc", ruleById.get(row.rule_id)?.original ?? row.topic);
            if (row.question) text(item, "Yêu cầu", row.question);
            text(item, "Phương thức", ({exact: "Khớp từ khóa chuẩn hóa", wildcard: "Áp dụng mọi chủ đề",
                qwen: "Phân loại ngữ nghĩa bằng Qwen", metadata: "Kiểm tra cấu trúc metadata"}[row.method] ?? row.method) + (row.reused ? " · Dùng lại quyết định" : ""));
            text(item, "Lý do", `${row.method === "wildcard" ? "Quy tắc áp dụng cho mọi chủ đề" :
                ruleReasons[row.reason] ?? row.reason} (${row.reason})`);
            text(item, "Verdict / method", `${row.verdict} / ${row.method}`);
            text(item, "Rule ID / version / revision", [row.rule_id, row.rule_version, row.rule_revision].join(" / "));
        }
    };
    if (decisions.length) {
        results.append(controls);
        filters.forEach(({select}) => select.addEventListener("change", filter));
    }
    results.append(table);
    filter();

    const outputPanel = details(panel, "Đầu ra, tài liệu và citation");
    text(outputPanel, "Payload đã đánh giá", [...new Set(output.map((row) => rulePayloads[row.payload_type] ?? row.payload_type))].join(" · ") || null);
    text(outputPanel, "Quyết định đầu ra cần giữ lại hoặc xác minh thêm",
        output.length ? output.filter((row) => row.verdict !== "different" && row.kind === "block_topic").length : null);
    if (outcome?.answer) details(outputPanel, "Câu trả lời đã công bố").append(element("pre", outcome.answer, "document-text"));
    const read = last(rows, "rule_read_documents");
    if (read) text(outputPanel, "Đọc nguyên văn", ruleStatuses[read.status] ?? read.status);
    for (const doc of last(rows, "rule_published_read")?.documents ?? []) {
        details(outputPanel, doc.filename).append(element("pre", doc.sections.join("\n\n"), "document-text"));
    }
    for (const row of citations) {
        const item = details(outputPanel, `${row.filename ?? "Citation"} · ${ruleStatuses[row.status] ?? row.status}`);
        text(item, "Lý do lọc", ruleReasons[row.reason] ?? row.reason);
        text(item, "Chunk ID", row.chunk_id);
    }
    if (citations.length) text(outputPanel, "Citation ở cổng lọc",
        `${citations.filter((row) => row.status === "filtered").length} bị loại · ${citations.filter((row) => row.status === "narrowed").length} thu hẹp`);
    const factGroups = rows.filter((row) => row.stage === "rule_fact_group");
    if (factGroups.length) text(outputPanel, "Nhóm fact đã xác minh",
        `${factGroups.filter((row) => row.status === "retained").length} giữ lại · ${factGroups.filter((row) => row.status === "filtered").length} bị loại`);
    if (published) text(outputPanel, "Citation cuối cùng", published.length);
    for (const source of published ?? []) {
        const item = details(outputPanel, `Citation đã công bố · ${source.filename}`);
        const excerpt = source.excerpt ?? rows.flatMap((record) => record.candidates ?? [])
            .findLast((candidate) => source.excerpt_ref != null && candidate.chunk_id === source.excerpt_ref &&
                candidate.excerpt != null)?.excerpt;
        text(item, "Quote", source.quote);
        text(item, "Excerpt", excerpt);
        text(item, "Chunk ID", source.chunk_id);
    }
    outputPanel.append(element("p", "Đối chiếu nguồn truy xuất, quote xác minh và lý do thiếu bằng chứng trong Evidence Selection Trace."));

    const cachePanel = details(panel, "Cache và revision");
    text(cachePanel, "Tra cache", cache?.hit ? `Hit · ${cache.hit}` : cache?.exact_checked || cache?.semantic_checked ?
        "Miss" : cache ? "Không chạy" : ["input", "context", "requirement"].includes(refusal?.phase) ?
            "Không chạy · Dừng trước tra cache" : null);
    text(cachePanel, "Policy version", cache?.dependencies?.policy);
    text(cachePanel, "Revision khi xử lý", snapshot?.revision ?? cache?.dependencies?.rule_revision);
    if (cache?.reason) text(cachePanel, "Lý do bỏ qua cache", ruleReasons[cache.reason] ?? cache.reason);
    if (cache?.hit) text(cachePanel, "Cổng đầu ra trên cache hit", cacheWrite?.discarded_hit ?
        "Đáp án bị giữ lại" : last(rows, "rule_output")?.status === "not_applicable" ? "Không áp dụng" :
            last(rows, "rule_output")?.status === "allowed" ? "Đã kiểm tra" : null);
    if (cacheWrite) text(cachePanel, "Lưu cache", ruleReasons[cacheWrite.reason] ?? cacheWrite.status);
    for (const row of revisions) text(cachePanel, row.status === "mismatch" ? "Revision đã đổi" : "Revision khớp",
        `dự kiến ${row.expected} / thực tế ${row.actual}`);
    return panel;
}

function renderEvidenceTrace(container, turn) {
    const evidence = turn.debug?.evidence_trace;
    const raw = element("details");
    raw.append(element("summary", "Raw JSON"), element("pre", JSON.stringify(turn, null, 2), "document-text"));
    container.append(renderRuleTrace(turn));
    if (!evidence) {
        container.append(element("p", "Evidence Selection Trace · NOT_AVAILABLE"), raw);
        return;
    }

    const records = evidence.records;
    const routing = records.find((record) => record.stage === "routing");
    const retrievals = records.filter((record) => record.stage === "retrieval");
    const configurations = records.filter((record) => record.stage === "retrieval_config");
    const citations = records.find((record) => record.stage === "final_citations")?.candidates ?? [];
    const documents = records.find((record) => record.stage === "documents")?.candidates ?? [];
    const excerpts = new Map();
    for (const record of records) {
        for (const candidate of record.candidates ?? []) {
            if (candidate.chunk_id != null && candidate.excerpt != null) excerpts.set(candidate.chunk_id, candidate.excerpt);
        }
    }
    const unavailable = "NOT_AVAILABLE";
    const overview = element("section", "", "evidence-trace-overview");
    const intent = turn.debug.events?.find(row => row.stage === "conversation_intent");
    if (intent) overview.append(element("p", `Ý định: ${intent.kind} · ${intent.action} · ${intent.requested_mode}`, "turn-intent"));
    for (const row of turn.debug.events ?? []) {
        if (row.stage === "answer_depth") overview.append(element("p",
            `Độ chi tiết: ${row.depth} · ${row.selected}/${row.limit} đoạn · ${row.adjacent} đoạn liền kề`));
        if (row.stage === "grounded_generation") overview.append(element("p",
            `Diễn giải: ${row.status} · ${row.reason} · ${row.depth}`, "generation-decision"));
    }
    overview.append(element("h3", "Evidence Selection Trace"), element("p", turn.question ?? unavailable),
        element("p", `Chuẩn hóa: ${routing?.normalized_question ?? unavailable}`),
        element("p", `Truy vấn hiệu lực: ${routing?.effective_question ?? unavailable}`),
        element("p", `Yêu cầu: ${routing?.requirements?.join(" · ") ?? unavailable}`),
        element("p", `Định tuyến: ${routing?.routes?.join(" · ") ?? unavailable} / ${routing?.source_mode ?? unavailable}`),
        element("p", `Trace: ${evidence.truncated || turn.debug.events_truncated ? "Bị cắt" : "Đầy đủ trong phạm vi ghi nhận"}`));
    const cache = evidence.cache?.kind;
    overview.append(element("p", cache
        ? `Cache hit (${cache}) · Retrieval và verification không chạy lại · Provenance: ${evidence.cache.provenance}`
        : "Cache: xử lý mới"));
    const truncated = evidence.truncated || turn.debug.events_truncated;
    if (truncated) overview.append(element("p", "Một phần dữ liệu đã vượt giới hạn lưu trace.", "evidence-notice"));
    const filters = element("div", "", "evidence-trace-filters");
    const list = element("div", "", "evidence-trace-table");
    const detail = element("div");
    const stages = element("nav", "", "evidence-trace-stages");
    stages.setAttribute("aria-label", "Giai đoạn lựa chọn bằng chứng");
    const facts = element("div");
    const attemptDetail = element("div");
    container.append(overview, stages, filters, facts, attemptDetail, list, detail, raw);

    const rows = new Map();
    const perAttempt = new Map();
    const identity = (candidate) => candidate.chunk_id ?? JSON.stringify([
        candidate.document_id, candidate.filename, candidate.page, candidate.context, candidate.excerpt,
    ]);
    const ensure = (record, candidate) => {
        const key = JSON.stringify([record.requirement_id, record.retrieval_id, identity(candidate)]);
        if (!rows.has(key)) rows.set(key, {data: {}, stages: new Set(), attempts: new Set(),
            reasons: new Set(), proposals: [], verified: [], decisions: [], record});
        const row = rows.get(key);
        for (const [field, value] of Object.entries(candidate)) {
            if (value != null && field !== "quote" && field !== "reason") row.data[field] = value;
        }
        row.stages.add(record.stage);
        if (record.verification_id) row.attempts.add(String(record.verification_id));
        if (candidate.reason) {
            row.reasons.add(candidate.reason);
            row.decisions.push({code: candidate.reason, stage: record.stage,
                attempt: record.verification_id, quote: candidate.quote});
        }
        return row;
    };
    for (const record of records) {
        if (!evidenceStages[record.stage] || record.stage === "final_citations") continue;
        if (record.stage === "verification") perAttempt.set(record.verification_id, record.candidates);
        const sent = perAttempt.get(record.verification_id);
        const candidates = [...(record.candidates ?? []), ...(record.unproposed ?? [])];
        if (record.stage === "verification_decision") {
            const source = sent?.[record.position - 1];
            if (source) candidates.push({...source, reason: record.reason});
            else if (record.chunk_id) candidates.push({chunk_id: record.chunk_id, reason: record.reason});
            else for (const chunk of record.chunks ?? []) candidates.push({chunk_id: chunk, reason: record.reason});
        }
        for (const candidate of candidates) {
            const source = sent?.[candidate.source_index - 1];
            if (!candidate.chunk_id && !candidate.filename && !source) continue;
            const row = ensure(record, {...source, ...candidate});
            if (candidate.quote && record.stage === "qwen_proposal") {
                row.proposals.push({attempt: record.verification_id, text: candidate.quote});
            }
            if (record.stage === "verified") row.verified.push({attempt: record.verification_id, text: candidate.quote});
        }
    }
    for (const candidate of citations) {
        const matches = [...rows.values()].filter((row) => identity(row.data) === identity(candidate)
            && (candidate.requirement_id == null || row.record.requirement_id === candidate.requirement_id));
        if (!matches.length) matches.push(ensure({stage: "final_citations", requirement_id: candidate.requirement_id}, candidate));
        for (const row of matches) {
            row.stages.add("final_citations");
            row.reasons.add("final_citation");
            row.citation = candidate;
        }
    }
    for (const row of rows.values()) {
        const doc = documents.find((item) => item.processing_key === row.data.processing_key);
        row.data.document_id ??= row.citation?.document_id ?? doc?.document_id;
        row.data.document_revision ??= row.citation?.document_revision ?? doc?.document_revision;
    }

    function select(label, choices) {
        const input = element("select");
        input.setAttribute("aria-label", label);
        input.append(new Option(label, ""), ...choices.map(([value, text]) => new Option(text, value)));
        input.addEventListener("change", () => {
            detail.replaceChildren();
            renderRows();
        });
        filters.append(input);
        return input;
    }
    const file = select("Tất cả tài liệu", [...new Set([...rows.values()].map((r) => r.data.filename).filter(Boolean))]
        .sort().map((name) => [name, name]));
    const requirements = records.filter((record) => record.stage === "requirement");
    const requirement = select("Tất cả yêu cầu", requirements.map((r) => [r.requirement_id, r.question]));
    const attempt = select("Tất cả lần xử lý", [
        ...retrievals.map((r) => [`r${r.retrieval_id}`, `Retrieval #${r.retrieval_id}`]),
        ...records.filter((r) => r.stage === "verification").map((r) =>
            [`v${r.verification_id}`, `Verification #${r.verification_id} · ${r.attempt}`]),
    ]);
    const stage = select("Tất cả giai đoạn", Object.entries(evidenceStages));
    const status = select("Tất cả trạng thái", [
        ["shortlist", "Trong shortlist"], ["verified", "Đã xác minh"], ["final_citations", "Được trích dẫn"],
        ...[...new Set([...rows.values()].flatMap((r) => [...r.reasons]))].sort().map((reason) => [reason, evidenceReason(reason)]),
    ]);
    for (const retrieval of configurations) {
        const config = retrieval.config;
        const section = element("details");
        section.append(element("summary", `Cấu hình retrieval #${retrieval.retrieval_id} · ${config.index_mode}`));
        if (config.rrf_constant != null) section.append(element("p",
            `RRF = ${config.keyword_weight}/(${config.rrf_constant} + rank keyword) + ${config.semantic_weight}/(${config.rrf_constant} + rank semantic) + metadata boost`));
        const values = element("dl", "", "evidence-metadata");
        const configLabels = {keyword_weight: "Trọng số từ khóa", semantic_weight: "Trọng số ngữ nghĩa",
            rrf_constant: "Hằng số RRF", minimum_similarity: "Ngưỡng cosine", relative_window: "Cửa sổ tương đối",
            semantic_top_k: "Ngữ nghĩa Top-K", shortlist_limit: "Giới hạn shortlist",
            metadata_step: "Điểm cộng mỗi metadata khớp", metadata_max_matches: "Số metadata khớp tối đa"};
        for (const [name, value] of Object.entries(config)) {
            values.append(element("dt", configLabels[name] ?? name),
                element("dd", Array.isArray(value) ? value.join(", ") : String(value ?? unavailable)));
        }
        section.append(values);
        overview.append(section);
    }
    const stageButtons = new Map();
    for (const key of evidenceOverviewStages) {
        const button = element("button", "", "evidence-stage");
        button.type = "button";
        button.append(element("strong", evidenceStages[key]), element("span"));
        button.addEventListener("click", () => {
            stage.value = stage.value === key ? "" : key;
            detail.replaceChildren();
            renderRows();
        });
        stageButtons.set(key, button);
        stages.append(button);
    }

    function showCandidate(row) {
        const d = row.data;
        detail.className = "evidence-candidate-detail";
        detail.replaceChildren(element("h4", d.filename ?? unavailable),
            element("p", row.citation ? "Được trích dẫn trong câu trả lời cuối" : "Chưa ghi nhận trong trích dẫn cuối"),
            element("h5", "Nội dung chunk"),
            element("pre", d.excerpt ?? excerpts.get(d.excerpt_ref) ?? unavailable, "document-text"));
        if (row.citation) detail.append(element("h5", "Trích dẫn cuối"),
            element("blockquote", row.citation.quote ?? "Trace không lưu nội dung trích dẫn."));
        const metadata = element("details");
        metadata.append(element("summary", "Metadata và định danh nguồn"));
        const metadataList = element("dl", "", "evidence-metadata");
        for (const [name, value] of Object.entries({
            "Chunk ID": d.chunk_id, "Document ID": d.document_id, "Revision": d.document_revision,
            "Memory ID": d.memory_id, "Trang": d.page, "Trang cuối": d.page_end,
            "Mục": d.context, "Processing key": d.processing_key,
        })) metadataList.append(element("dt", name), element("dd", value ?? unavailable));
        metadata.append(metadataList);
        detail.append(metadata);

        const scoring = element("details");
        scoring.append(element("summary", "Điểm chính xác và thành phần RRF"));
        const scores = element("dl", "", "evidence-metadata");
        for (const [name, value] of Object.entries({
            "BM25": d.bm25, "Cosine": d.similarity, "Khoảng cách vector": d.distance,
            "Điểm RRF": d.rrf, "Đóng góp từ khóa": d.keyword_contribution,
            "Đóng góp ngữ nghĩa": d.semantic_contribution, "Điểm cộng metadata": d.metadata_boost,
        })) scores.append(element("dt", name), element("dd", value ?? unavailable));
        scoring.append(scores);
        detail.append(scoring, element("h5", "Quyết định đã ghi nhận"));
        const reasons = element("ul");
        for (const code of row.reasons) {
            const item = element("li", `${evidenceReason(code)} `);
            item.append(element("code", code));
            const quotes = new Set(row.decisions.filter((decision) => decision.code === code && decision.quote)
                .map((decision) => decision.quote));
            for (const quote of quotes) item.append(element("blockquote", quote));
            reasons.append(item);
        }
        detail.append(row.reasons.size ? reasons : element("p", "Trace không ghi lý do cho nguồn này."));
        for (const [label, values] of [["Qwen proposal", row.proposals], ["Backend verified", row.verified]]) {
            detail.append(element("h5", label));
            const visible = values.filter((item) => !attempt.value.startsWith("v") || `v${item.attempt}` === attempt.value);
            for (const item of visible) {
                const run = records.find((record) => record.stage === "verification" && record.verification_id === item.attempt);
                const method = directEvidenceAttempts.has(run?.attempt) ? "Backend xác minh trực tiếp, không gọi Qwen" : `Lần #${item.attempt}`;
                detail.append(element("p", method), element("blockquote", item.text ?? unavailable));
            }
            if (!visible.length) detail.append(element("p", unavailable));
        }
        for (const [label, endpoint, id] of [["Mở chunk", "chunks", d.chunk_id], ["Mở tài liệu", "documents", d.document_id]]) {
            if (!id) continue;
            const button = element("button", label, "quiet");
            button.type = "button";
            button.addEventListener("click", async () => {
                const result = element("p", "Đang tải…");
                detail.append(result);
                try {
                    const live = await api(`/developer/${endpoint}/${id}`);
                    if (d.processing_key && live.processing_key !== d.processing_key ||
                        endpoint === "documents" && d.document_revision != null && live.revision !== d.document_revision) {
                        result.textContent = "Phiên bản trong trace không còn khả dụng.";
                    } else if (endpoint === "documents") {
                        const link = element("a", live.filename);
                        link.href = `/api/attachments/${id}`;
                        result.replaceChildren(link);
                    } else {
                        result.replaceWith(element("pre", live.text, "document-text"));
                    }
                } catch (error) {
                    result.textContent = error.message;
                }
            });
            detail.append(button);
        }
    }

    function renderRows() {
        const inScope = (record) => (!requirement.value || String(record.requirement_id) === requirement.value) &&
            (!attempt.value.startsWith("r") || `r${record.retrieval_id}` === attempt.value) &&
            (!attempt.value.startsWith("v") || `v${record.verification_id}` === attempt.value);
        const shortlistIdentity = (record) => {
            const shortlist = records.find((item) => item.stage === "shortlist" &&
                item.retrieval_id === record.retrieval_id && item.requirement_id === record.requirement_id);
            return shortlist && new Set(shortlist.candidates.map((candidate) => candidate.chunk_id));
        };
        const factRecords = records.filter((record) => inScope(record) &&
            (!file.value || record.candidates?.some((candidate) => candidate.filename === file.value)));
        facts.replaceChildren(evidenceFactPanel(factRecords, shortlistIdentity, truncated));
        for (const [key, button] of stageButtons) {
            const stageRows = [...rows.values()].filter((row) => row.stages.has(key));
            const present = records.some((record) => record.stage === key);
            const skippedSemantic = key === "semantic" && skippedSemanticSearch(turn, records);
            const skippedFusion = key === "fusion" && !present &&
                records.some((record) => record.stage === "retrieval_fallback") && !truncated;
            const notRun = key !== "final_citations" && (cache || skippedSemantic || skippedFusion);
            const count = key === "final_citations" ? citations.length : stageRows.length;
            const ftsOnly = key === "fusion" && count && !stageRows.some((row) => row.data.fusion_status === "scored");
            const semanticError = key === "semantic" && turn.debug.events?.some((event) =>
                event.stage === "semantic" && ["failed", "aborted"].includes(event.status));
            const verified = key === "verification" && records.find((record) => record.stage === "verified");
            let description = ftsOnly ? "chỉ từ khóa" : "đã ghi nhận";
            if (verified) description = `${stageRows.filter((row) => row.verified.length > 0).length} đã xác minh`;
            button.lastElementChild.textContent = present ? (count
                ? `${count} ${key === "final_citations" ? "nguồn" : "ứng viên"} · ${description}`
                : "0 ứng viên · không có kết quả") : notRun ? "Không chạy"
                : semanticError ? "Đã thử · truy xuất thất bại" : "Thiếu dữ liệu trace";
            button.setAttribute("aria-pressed", String(stage.value === key));
        }
        attemptDetail.replaceChildren();
        const showChecks = attempt.value.startsWith("v") || ["verification", "qwen_proposal", "verified",
            "verification_check", "verification_decision", "conflict_verification"].includes(stage.value);
        if (showChecks) for (const [id, sources] of perAttempt) {
            if (attempt.value.startsWith("v") && attempt.value !== `v${id}`) continue;
            const events = records.filter((record) => record.verification_id === id);
            const verification = events.find((record) => record.stage === "verification");
            if (requirement.value && String(verification.requirement_id) !== requirement.value ||
                attempt.value.startsWith("r") && `r${verification.retrieval_id}` !== attempt.value) continue;
            const item = element("details");
            item.open = attempt.value.startsWith("v");
            const verified = events.find((record) => record.stage === "verified");
            const direct = directEvidenceAttempts.has(verification.attempt);
            item.append(element("summary", `Lần #${id} · ${direct ? "Backend xác minh trực tiếp" : verification.attempt} · ${verified?.status ?? unavailable}`),
                element("p", verification.question),
                element("p", `${direct ? "Nguồn backend kiểm tra" : "Nguồn gửi Qwen"}: ${sources.map((source) => `#${source.source_index} ${source.filename}`).join(" · ")}`),
                element("p", Object.entries(verification.config).map(([name, value]) => `${name}=${value}`).join(" · ")));
            for (const record of events) {
                if (record.stage === "verification_decision") item.append(element("p",
                    `${evidenceReason(record.reason)}${record.position != null ? ` · nguồn #${record.position}` : ""}`));
                if (record.stage === "verification_check") item.append(element("p",
                    `${record.check} · ${record.passed ? "PASS" : "FAIL"}`));
                if (record.stage === "conflict_verification") {
                    item.append(element("p", `Backend ${record.confirmed ? "xác nhận mâu thuẫn" : "chưa xác nhận mâu thuẫn"}`));
                    for (const candidate of record.candidates) item.append(element("p",
                        `${candidate.filename} · ${candidate.quote ?? unavailable}`));
                }
            }
            attemptDetail.append(item);
        }
        const table = element("table");
        const header = table.createTHead().insertRow();
        for (const title of ["Tài liệu", "Chunk / bản", "BM25 / rank", "Cosine / rank", "RRF / rank",
            "Shortlist", "Kiểm chứng", "Trích dẫn", "Lý do"]) {
            const cell = element("th", title);
            cell.scope = "col";
            header.append(cell);
        }
        const body = table.createTBody();
        const print = (value) => value ?? "—";
        const rankField = {keyword_match: "fts_match_rank", keyword: "keyword_rank", semantic: "semantic_result_rank",
            fusion: "fusion_rank", reprioritization: "reprioritized_rank"}[stage.value];
        const ordered = [...rows.values()];
        if (rankField) ordered.sort((a, b) => (a.data[rankField] ?? Infinity) - (b.data[rankField] ?? Infinity));
        for (const row of ordered) {
            const d = row.data;
            if (file.value && d.filename !== file.value ||
                requirement.value && String(row.record.requirement_id) !== requirement.value ||
                attempt.value.startsWith("r") && `r${row.record.retrieval_id}` !== attempt.value ||
                attempt.value.startsWith("v") && !row.attempts.has(attempt.value.slice(1)) ||
                stage.value && !row.stages.has(stage.value) ||
                status.value && !row.stages.has(status.value) && !row.reasons.has(status.value)) continue;
            const tr = body.insertRow();
            if (row.citation) tr.classList.add("evidence-cited");
            const button = element("button", d.filename ?? unavailable, "quiet");
            button.type = "button";
            button.addEventListener("click", () => showCandidate(row));
            tr.insertCell().append(button);
            const checkAttempt = (item) => !attempt.value.startsWith("v") || `v${item.attempt}` === attempt.value;
            const decisions = row.decisions.filter(checkAttempt);
            const rejected = decisions.some((decision) => decision.stage === "verification_decision");
            const notProposed = decisions.some((decision) => decision.code === "qwen_not_proposed");
            const shortlistStatus = row.stages.has("shortlist") ? "Được giữ"
                : [...row.reasons].some((code) => shortlistExclusions.has(code)) ? "Bị loại khỏi shortlist" : "—";
            const rrf = d.fusion_status === "fts_tail" ? "FTS nối đuôi · không tính RRF"
                : d.fusion_status === "keyword_only" ? "Chỉ từ khóa · không tính RRF"
                    : `${evidenceScore(d.rrf)} / ${print(d.fusion_rank)} → ${print(d.reprioritized_rank)}`;
            for (const value of [
                `${print(d.chunk_id)} / ${print(d.document_revision)}`,
                `${evidenceScore(d.bm25)} / ${print(d.fts_match_rank)} → ${print(d.keyword_rank)} → ${print(d.lexical_rank)}`,
                `${evidenceScore(d.similarity)} / ${print(d.vector_rank)} → ${print(d.semantic_result_rank)} → ${print(d.semantic_rank)}`,
                rrf, shortlistStatus,
                row.verified.some(checkAttempt) ? "Đã xác minh" : rejected ? "Backend đã bác đề xuất"
                    : row.proposals.some(checkAttempt) ? "Có đề xuất" : notProposed ? "Qwen không đề xuất" : "—",
                row.citation ? "Được trích dẫn" : "—",
            ]) tr.insertCell().textContent = value;
            for (const [index, value] of [[2, d.bm25], [3, d.similarity], [4, d.rrf]]) {
                if (value != null) tr.cells[index].title = String(value);
            }
            const reasonList = element("ul", "", "evidence-row-reasons");
            const rowReasons = new Map(decisions.map((item) => [item.code, item.stage]));
            if (row.citation) rowReasons.set("final_citation", "final_citations");
            for (const [code, decisionStage] of rowReasons) {
                const scope = decisionStage === "fact_decision" ? "Câu trong chunk · " : "";
                reasonList.append(element("li", scope + evidenceReason(code)));
            }
            tr.insertCell().append(reasonList.children.length ? reasonList : element("span", "Chưa ghi nhận"));
        }
        list.replaceChildren(body.rows.length ? table : element("p", "Không có ứng viên hiển thị với bộ lọc hiện tại."));
    }
    renderRows();
}

async function loadDeveloperPage(offset = 0) {
    const request = ++developerRequest;
    const [dataset, kind] = $("#developer-dataset").value.split(":");
    const canSearch = !["overview", "vectors", "cache-stats"].includes(dataset);
    $("#developer-query-label").hidden = !canSearch;
    $("#developer-outcome-label").hidden = dataset !== "turns";
    const query = new URLSearchParams({ limit: developerPageSize, offset,
        q: canSearch ? $("#developer-query").value : "" });
    if (kind) query.set("kind", kind);
    if (dataset === "turns" && $("#developer-outcome").value) query.set("outcome", $("#developer-outcome").value);
    const status = $("#developer-status");
    const results = $("#developer-results");
    const detail = $("#developer-detail");
    const previousButton = $("#developer-previous");
    const nextButton = $("#developer-next");
    status.textContent = "Đang tải dữ liệu…";
    results.replaceChildren();
    detail.textContent = "";
    detail.hidden = previousButton.hidden = nextButton.hidden = true;
    try {
        const data = await api("/developer/" + dataset + "?" + query);
        if (request !== developerRequest) return;
        if (!data.items) {
            results.append(element("pre", JSON.stringify(data, null, 2), "document-text"));
        } else {
            developerOffset = offset;
            developerNext = data.next_offset;
            previousButton.hidden = offset === 0;
            nextButton.hidden = developerNext === null;
            if (dataset === "cache-stats") {
                const summary = data.summary;
                const rate = summary.hit_rate === null ? "—" : (summary.hit_rate * 100).toFixed(1) + "%";
                results.append(element("p", `7 ngày · ${summary.lookups} lượt tra · Dùng lại ${rate} · Exact ${summary.counts.exact || 0} · Semantic ${summary.counts.semantic || 0} · Trượt ${summary.counts.miss || 0}`));
                results.append(element("pre", JSON.stringify(summary, null, 2), "document-text"));
            }
            for (const item of data.items) {
                if (["documents", "memory", "chunks", "turns"].includes(dataset)) {
                    const label = item.filename || item.source || item.question || ("#" + item.id);
                    const button = element("button", "#" + item.id + " · " + label + (item.status ? " · " + item.status : ""), "quiet");
                    button.type = "button";
                    button.addEventListener("click", async () => {
                        status.textContent = "Đang tải chi tiết…";
                        try {
                            const row = await api("/developer/" + dataset + "/" + item.id);
                            if (request !== developerRequest) return;
                            detail.replaceChildren();
                            if (dataset === "turns") renderEvidenceTrace(detail, row);
                            else detail.append(element("pre", JSON.stringify(row, null, 2), "document-text"));
                            detail.hidden = false;
                            status.textContent = "";
                        } catch (error) {
                            if (request === developerRequest) status.textContent = error.message;
                        }
                    });
                    const line = element("p");
                    line.append(button);
                    results.append(line);
                } else {
                    results.append(element("pre", JSON.stringify(item, null, 2), "document-text"));
                }
            }
            if (data.items.length === 0) results.append(element("p", "Không có dữ liệu phù hợp."));
        }
        status.textContent = "";
    } catch (error) {
        if (request === developerRequest) status.textContent = error.message;
    }
}

$("#developer-inspector").addEventListener("toggle", (event) => {
    if (event.currentTarget.open) loadDeveloperPage();
});
$("#developer-filter").addEventListener("submit", (event) => {
    event.preventDefault();
    loadDeveloperPage();
});
$("#developer-dataset").addEventListener("change", () => loadDeveloperPage());
$("#developer-previous").addEventListener("click", () => loadDeveloperPage(Math.max(0, developerOffset - developerPageSize)));
$("#developer-next").addEventListener("click", () => {
    if (developerNext !== null) loadDeveloperPage(developerNext);
});

const ruleKind = $("#rule-kind");
const ruleTopic = $("#rule-topic");
const ruleStyle = $("#rule-style");
const ruleScope = $("#rule-scope");
const ruleNames = { style: "Kiểu trình bày", block_topic: "Không trả lời", require_sources: "Bắt buộc nguồn" };

function configureRuleForm() {
    const style = ruleKind.value === "style";
    $("#rule-topic-label").hidden = style;
    $("#rule-style-label").hidden = !style;
    ruleTopic.required = !style && ruleKind.value !== "require_sources";
    ruleTopic.placeholder = ruleKind.value === "require_sources" ? "Để trống nếu áp dụng cho mọi chủ đề" : "Tên chủ đề";
}

function resetRuleForm(rule = null) {
    editedRule = rule;
    $("#rule-form").reset();
    if (rule) {
        ruleKind.value = rule.kind;
        if (rule.kind === "style") ruleStyle.value = rule.value;
        else ruleTopic.value = rule.value === "*" ? "" : rule.value;
    }
    ruleScope.options[1].disabled = !active;
    ruleScope.value = rule?.conversation_id ? "conversation" : "global";
    $("#rule-save").textContent = rule ? "Lưu thay đổi" : "Thêm quy tắc";
    $("#rule-cancel").hidden = !rule;
    configureRuleForm();
}

async function renderRules() {
    const state = await api(`/rules${active ? `?conversation_id=${active.id}` : ""}`);
    $("#system-rules").replaceChildren(...state.system.map(rule => element("li", rule.content)));
    $("#dynamic-rules").replaceChildren(...state.dynamic.map(rule => {
        const card = element("section", "", "memory-detail");
        const scope = rule.conversation_id ? "Hội thoại đang chọn" : "Toàn ứng dụng";
        card.append(element("h3", `#${rule.id} · ${ruleNames[rule.kind]}`), element("p", rule.original),
            element("p", `${scope} · ${rule.active ? "Đang bật" : "Đã tắt"}`, "memory-meta"));
        const actions = element("div", "", "actions");
        const edit = element("button", "Sửa", "quiet");
        edit.addEventListener("click", () => { resetRuleForm(rule); ruleKind.focus(); });
        const toggle = element("button", rule.active ? "Tắt" : "Bật", "quiet");
        toggle.addEventListener("click", () => runAction(async () => {
            const { original,kind,value,conversation_id,version } = rule;
            await api(`/rules/${rule.id}`,jsonOptions("PUT",{ original,kind,value,conversation_id,version,active:!rule.active }));
            await renderRules();
            resetRuleForm();
            rulesFeedback.textContent = "Đã cập nhật quy tắc.";
        }));
        const remove = element("button", "Xóa", "quiet danger");
        remove.addEventListener("click", () => {
            if (window.confirm(`Xóa quy tắc #${rule.id}?`)) runAction(async () => {
                await api(`/rules/${rule.id}?version=${rule.version}`,{method:"DELETE"});
                await renderRules();
                resetRuleForm();
                rulesFeedback.textContent = "Đã xóa quy tắc.";
            });
        });
        actions.append(edit,toggle,remove);
        card.append(actions);
        return card;
    }));
    if (!state.dynamic.length) $("#dynamic-rules").append(element("p", "Chưa có quy tắc động trong phạm vi này.", "feedback"));
}

rulesButton.addEventListener("click", () => runAction(async () => {
    if (!rulesView.hidden) return openConversation(active?.id);
    rulesView.hidden = false;
    memoryView.hidden = chatView.hidden = true;
    memoryButton.removeAttribute("aria-current");
    rulesButton.setAttribute("aria-current", "page");
    $("#conversation-actions").hidden = true;
    $("#conversation-title").textContent = "Quy tắc";
    renderConversations();
    toggleSidebar(false);
    resetRuleForm();
    await renderRules();
}));
ruleKind.addEventListener("change", configureRuleForm);
$("#rule-cancel").addEventListener("click", () => resetRuleForm());
$("#rule-form").addEventListener("submit", event => {
    event.preventDefault();
    runAction(async () => {
        rulesFeedback.textContent = "";
        const kind = ruleKind.value;
        const value = kind === "style" ? ruleStyle.value : ruleTopic.value.trim() || "*";
        const display = kind === "style" ? ruleStyle.selectedOptions[0].textContent : value === "*" ? "Mọi chủ đề" : value;
        const payload = { kind,value,original:`${ruleNames[kind]} · ${display}`,
            conversation_id:ruleScope.value === "conversation" ? active.id : null,
            active:editedRule ? Boolean(editedRule.active) : true,version:editedRule?.version ?? null };
        await api(editedRule ? `/rules/${editedRule.id}` : "/rules",jsonOptions(editedRule ? "PUT" : "POST",payload));
        await renderRules();
        resetRuleForm();
        rulesFeedback.textContent = "Đã lưu quy tắc.";
    });
});
$("#memory-search-form").addEventListener("submit", (event) => {
    event.preventDefault();
    runAction(renderMemory);
});
$("#clear-memory").addEventListener("click", () => {
    if (window.confirm("Xóa toàn bộ kiến thức đã học trong Memory?")) runAction(async () => {
        await api("/memory", { method: "DELETE" });
        await renderMemory();
    });
});

async function openAccount(user) {
    currentUser = user;
    $("#account-name").textContent = user.username;
    $("#auth-form").reset();
    $("#auth-error").textContent = "";
    $("#auth-view").hidden = true;
    workspace.hidden = false;
    await runAction(loadConversations);
}

async function loadConversations() {
    conversations = await api("/conversations");
    const requestedId = new URLSearchParams(location.search).get("conversation");
    const selected = conversations.find((item) => String(item.id) === requestedId) ?? conversations[0];
    if (selected) await openConversation(selected.id);
    else await createConversation();
}

function endAccountSession() {
    if (accountRequests.signal.aborted) return;
    workspace.hidden = true;
    accountRequests.abort();
    currentUser = active = editedRule = null;
    conversations = [];
    attachments = [];
    renderAttachments();
    memoryQuery = "";
    pendingTurns.clear();
    reprocessing.clear();
    developerRequest++;
    $("#developer-inspector").hidden = true;
    $("#developer-inspector").open = false;
    $("#developer-filter").reset();
    for (const selector of ["#conversation-list", "#messages", "#pending-files", "#memory-list", "#memory-detail",
        "#dynamic-rules", "#system-rules", "#account-name", "#conversation-title", "#rules-feedback",
        "#memory-feedback", "#chat-error", "#document-library", "#document-library-status", "#document-name-conflict",
        "#developer-results", "#developer-detail", "#developer-status"]) {
        $(selector).replaceChildren();
    }
    for (const selector of ["#question", "#memory-search", "#rule-topic", "#document-file", "#library-file"]) {
        $(selector).value = "";
    }
    location.replace("/");
}

accountChannel.addEventListener("message", endAccountSession);

$("#auth-switch").addEventListener("click", () => {
    registering = !registering;
    const title = registering ? "Tạo tài khoản" : "Đăng nhập";
    $("#auth-heading").textContent = title;
    $("#auth-submit").textContent = title;
    $("#auth-switch").textContent = registering ? "Quay lại đăng nhập" : "Tạo tài khoản";
    $("#auth-name-label").firstChild.textContent = registering ? "Tên tài khoản" : "Tên tài khoản hoặc email";
    $("#auth-password").autocomplete = registering ? "new-password" : "current-password";
    for (const name of ["email", "confirm"]) {
        $(`#auth-${name}-label`).hidden = !registering;
        const input = $(`#auth-${name}`);
        input.disabled = !registering;
        input.required = registering;
        input.value = "";
    }
    $("#auth-password").value = "";
    $("#auth-error").textContent = "";
});

$("#auth-form").addEventListener("submit", async (event) => {
    event.preventDefault();
    const submit = $("#auth-submit");
    const toggle = $("#auth-switch");
    const feedback = $("#auth-error");
    const identity = $("#auth-name").value;
    const password = $("#auth-password").value;
    if (registering && password !== $("#auth-confirm").value) {
        feedback.textContent = "Mật khẩu nhập lại không khớp.";
        return;
    }
    submit.disabled = toggle.disabled = true;
    feedback.textContent = "";
    try {
        if (registering) {
            await api("/auth/register", jsonOptions("POST", { username: identity, email: $("#auth-email").value, password }));
        }
        const user = await api("/auth/login", jsonOptions("POST", { identity, password }));
        accountChannel.postMessage("session-changed");
        await openAccount(user);
    } catch (error) {
        feedback.textContent = error.message;
        $("#auth-password").value = $("#auth-confirm").value = "";
    } finally {
        submit.disabled = toggle.disabled = false;
    }
});

$("#logout").addEventListener("click", async (event) => {
    const button = event.currentTarget;
    button.disabled = true;
    try {
        await api("/auth/logout", { method: "POST" });
        accountChannel.postMessage("session-changed");
        endAccountSession();
    } catch (error) {
        if (error.status !== 401) {
            chatError.textContent = error.message;
            button.disabled = false;
        }
    }
});

window.addEventListener("pageshow", (event) => {
    if (event.persisted) endAccountSession();
});
api("/auth/me").then(openAccount).catch((error) => {
    $("#auth-view").hidden = false;
    if (error.status !== 401) $("#auth-error").textContent = error.message;
});
