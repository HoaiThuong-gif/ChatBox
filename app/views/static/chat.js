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

function appendMessage(role, content, sources = [], files = [], cached = false, readDocuments = [], status = {}) {
    const message = element("article", "", `message message--${role}`);
    message.append(element("h3", role === "user" ? "Bạn" : "AI"));
    if (files.length) {
        const cards = element("div", "", "file-list");
        cards.append(...files.map((file) => fileCard(file)));
        message.append(cards);
    }
    if (status.clarification) message.append(element("p", "Cần làm rõ câu hỏi", "cache-note"));
    if (content) message.append(element("p", content));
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
    for (const source of sources) {
        const details = element("details", "", "source");
        details.open = !status.evidence;
        const page = source.page ? ` · ${pageLabel(source)}` : "";
        const origin = source.memory_id ? "Memory" : "Nguồn";
        const revision = source.document_revision ? ` · Bản ${source.document_revision}` : "";
        details.append(element("summary", `${origin} · ${source.filename}${page}${revision}`),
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
        "#answer-mode", "#send-button"]) {
        $(selector).disabled = busy || !active || Boolean(pending);
    }
    for (const button of document.querySelectorAll("#conversation-list button, #pending-files button, #memory-view button, #rules-view button")) {
        button.disabled = busy || reprocessing.has(button.dataset.reprocessId)
            || (Boolean(pending) && button.closest("#pending-files") !== null)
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

function renderAttachments() {
    $("#pending-files").replaceChildren(...attachments.map((file, index) => fileCard(file, () => {
        attachments.splice(index, 1);
        renderAttachments();
    })));
}

function addAttachments(files) {
    for (const file of files) {
        if (attachments.length >= 4) {
            chatError.textContent = "Mỗi tin nhắn đính kèm tối đa 4 tệp.";
            break;
        }
        if (!/\.(md|pdf|docx?)$/i.test(file.filename) || file.byte_size > 5 * 1024 * 1024) {
            chatError.textContent = "Chọn tệp .md, .pdf, .doc hoặc .docx, tối đa 5 MB mỗi tệp.";
            continue;
        }
        if (!attachments.some((current) => current.filename === file.filename && current.byte_size === file.byte_size
            && current.local.lastModified === file.local.lastModified)) {
            attachments.push(file);
        }
    }
    renderAttachments();
}

async function openConversation(id) {
    const same = active?.id === id;
    const pendingAtLoad = pendingTurns.get(id);
    let loaded = id ? await api(`/conversations/${id}`) : null;
    if (pendingAtLoad && !pendingTurns.has(id)) loaded = await api(`/conversations/${id}`);
    active = loaded;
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
    for (const file of attachments) formData.append("files", file.local);
    const pending = {
        question: question || "Đọc tài liệu đính kèm.",
        files: attachments.map(({ filename, byte_size }) => ({ filename, byte_size })),
        status: attachments.length ? "Đang đọc tài liệu và xử lý tin nhắn…" : "Đang xử lý tin nhắn…",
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
        row.append(link, element("span", ` · Bản ${document.revision} `), replace, replacement, remove);
        return row;
    }));
}

$("#document-library-form").addEventListener("submit", (event) => {
    event.preventDefault();
    const file = $("#library-file").files[0];
    if (file) runAction(() => updateLibrary(file));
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

async function loadDeveloperPage(offset = 0) {
    const request = ++developerRequest;
    const [dataset, kind] = $("#developer-dataset").value.split(":");
    const canSearch = !["overview", "vectors"].includes(dataset);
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
                            detail.textContent = JSON.stringify(row, null, 2);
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
