const $ = (selector) => document.querySelector(selector);
const form = $("#chat-form");
const questionInput = $("#question");
const historyList = $("#conversation-list");
const messages = $("#messages");
const conversation = $(".conversation");
const chatView = $("#chat-view");
const memoryView = $("#memory-view");
const chatError = $("#chat-error");
const waiting = $("#waiting");
const memoryFeedback = $("#memory-feedback");
const newButton = $("#new-conversation");
const memoryButton = $("#open-memory");
const documentInput = $("#document-file");
const modeInput = $("#answer-mode");

let conversations = [];
let active = null;
let attachments = [];
let busy = false;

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

function appendMessage(role, content, sources = [], files = [], cached = false, readDocuments = []) {
    const message = element("article", "", `message message--${role}`);
    message.append(element("h3", role === "user" ? "Bạn" : "AI"));
    if (files.length) {
        const cards = element("div", "", "file-list");
        cards.append(...files.map((file) => fileCard(file)));
        message.append(cards);
    }
    if (content) message.append(element("p", content));
    for (const document of readDocuments) message.append(renderReadDocument(document));
    if (cached) message.append(element("p", "Dùng lại câu trả lời đã lưu", "cache-note"));
    for (const source of sources) {
        // Nội dung file và nguồn luôn được hiển thị dưới dạng văn bản.
        const details = element("details", "", "source");
        details.open = true;
        const page = source.page ? ` · Trang ${source.page}` : "";
        const origin = source.memory_id ? "Memory" : "Nguồn";
        details.append(element("summary", `${origin} · ${source.filename}${page}`), element("p", source.excerpt));
        message.append(details);
    }
    $("#welcome").hidden = true;
    messages.append(message);
    return message;
}

async function api(path, options) {
    let response;
    try {
        response = await fetch(`/api${path}`, { ...options, cache: "no-store" });
    } catch {
        throw new Error("Không kết nối được với FastAPI.");
    }
    if (response.status === 204) return;
    const data = await response.json().catch(() => null);
    if (!response.ok || data === null) {
        const detail = typeof data?.detail === "string" ? data.detail : data?.detail?.[0]?.msg;
        throw new Error(detail || "Không xử lý được yêu cầu. Hãy thử lại.");
    }
    return data;
}

function jsonOptions(method, data) {
    return { method, headers: { "Content-Type": "application/json" }, body: JSON.stringify(data) };
}

function syncControls() {
    newButton.disabled = busy;
    memoryButton.disabled = busy;
    for (const selector of ["#rename-conversation", "#delete-conversation", "#attach-file", "#question",
        "#answer-mode", "#send-button"]) {
        $(selector).disabled = busy || !active;
    }
    for (const button of document.querySelectorAll("#conversation-list button, #pending-files button, #memory-view button")) {
        button.disabled = busy || (button.id === "clear-memory" && !$("#memory-list button"));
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
        (memoryView.hidden ? chatError : memoryFeedback).textContent = error.message;
    } finally {
        busy = false;
        waiting.textContent = "";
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
    active = id ? await api(`/conversations/${id}`) : null;
    const url = new URL(location.href);
    if (active) url.searchParams.set("conversation", active.id);
    else url.searchParams.delete("conversation");
    history.replaceState(null, "", url);
    chatView.hidden = false;
    memoryView.hidden = true;
    memoryButton.removeAttribute("aria-current");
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
        appendMessage(message.role, message.content, message.sources, message.attachments, false, message.read_documents);
    }
    conversation.scrollTop = conversation.scrollHeight;
    renderConversations();
    toggleSidebar(false);
}

async function createConversation() {
    const item = await api("/conversations", jsonOptions("POST", {}));
    conversations.unshift(item);
    await openConversation(item.id);
}

form.addEventListener("submit", (event) => {
    event.preventDefault();
    const question = questionInput.value.trim();
    if (!active || (!question && !attachments.length)) {
        chatError.textContent = "Nhập câu hỏi hoặc đính kèm tệp.";
        return;
    }
    runAction(async () => {
        const formData = new FormData();
        formData.set("question", question);
        formData.set("mode", modeInput.value);
        for (const file of attachments) {
            formData.append("files", file.local);
        }

        const pending = appendMessage("user", question || "Đọc tài liệu đính kèm.", [], attachments.map(
            (file) => ({ filename: file.filename, byte_size: file.byte_size }),
        ));
        conversation.scrollTop = conversation.scrollHeight;
        try {
            const reply = await api(`/conversations/${active.id}/turns`, { method: "POST", body: formData });
            pending.remove();
            appendMessage("user", question || "Đọc tài liệu đính kèm.", [], reply.attachments);
            appendMessage("assistant", reply.answer, reply.sources, [], reply.cached, reply.read_documents);
            questionInput.value = "";
            attachments = [];
            renderAttachments();
            conversation.scrollTop = conversation.scrollHeight;
        } catch (error) {
            pending.remove();
            $("#welcome").hidden = messages.childElementCount > 0;
            throw error;
        }
    }, attachments.length ? "Đang đọc tài liệu và xử lý tin nhắn…" : "Đang xử lý tin nhắn…").then(() => questionInput.focus());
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
    const status = item.status === "needs_review" ? "Cần kiểm tra" : "Đã học";
    return `${kind} · ${status} · ${date.toLocaleString("vi-VN")}`;
}

async function showMemoryItem(id) {
    const item = await api(`/memory/${id}`);
    const detail = $("#memory-detail");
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
    if (item.can_reprocess) {
        const retry = element("button", "Xử lý lại tài liệu", "quiet");
        retry.type = "button";
        retry.addEventListener("click", () => runAction(async () => {
            memoryFeedback.textContent = "Đang đọc lại tệp gốc…";
            const result = await api(`/memory/${id}/reprocess`, { method: "POST" });
            await renderMemory();
            await showMemoryItem(id);
            memoryFeedback.textContent = result.status === "learned"
                ? "Đã xử lý lại tài liệu."
                : "Giữ bản trích xuất cũ. Tài liệu cần kiểm tra.";
        }));
        detail.append(retry);
    }
    if (item.review_reason) detail.append(element("p", item.review_reason, "memory-meta"));
    if (item.pages?.length) {
        const methods = element("ul");
        for (const page of item.pages) {
            const note = page.warning || page.layout_warning;
            const tables = page.tables ? ` · ${page.tables} bảng` : "";
            methods.append(element("li", `Trang ${page.page} · ${page.method}${tables}${note ? ` · ${note}` : ""}`));
        }
        detail.append(methods);
    }
    if (item.extracted_text !== null && item.extracted_text !== undefined) {
        const text = element("pre", item.extracted_text, "document-text");
        text.tabIndex = 0;
        detail.append(text);
    } else {
        for (const chunk of item.chunks) {
            const section = element("section");
            if (chunk.page) section.append(element("strong", `Trang ${chunk.page}`, "memory-meta"));
            section.append(element("p", chunk.text));
            detail.append(section);
        }
    }
    for (const button of $("#memory-list").querySelectorAll("button")) {
        button.setAttribute("aria-current", String(button.dataset.id === String(id)));
    }
}

async function renderMemory() {
    const list = $("#memory-list");
    const query = $("#memory-search").value.trim();
    const items = await api(`/memory?q=${encodeURIComponent(query)}`);
    list.replaceChildren();
    $("#memory-detail").replaceChildren();
    $("#clear-memory").hidden = query.length > 0;
    if (!items.length) {
        list.textContent = query ? "Không tìm thấy mục phù hợp." : "Memory chưa có kiến thức.";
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
    await showMemoryItem(items[0].id);
}

memoryButton.addEventListener("click", () => runAction(async () => {
    if (!memoryView.hidden) {
        await openConversation(active?.id);
        return;
    }
    memoryView.hidden = false;
    chatView.hidden = true;
    $("#conversation-actions").hidden = true;
    $("#conversation-title").textContent = "Memory";
    memoryButton.setAttribute("aria-current", "page");
    renderConversations();
    toggleSidebar(false);
    await renderMemory();
}));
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

runAction(async () => {
    conversations = await api("/conversations");
    const requestedId = new URLSearchParams(location.search).get("conversation");
    const selected = conversations.find((item) => String(item.id) === requestedId) ?? conversations[0];
    if (selected) await openConversation(selected.id);
    else await createConversation();
});
