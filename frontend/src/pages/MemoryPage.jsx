import { useState } from "react";
import { extractApiError } from "../api/client.js";

const MEMORY_CATEGORIES = [
  "Preferences",
  "Work",
  "Learning",
  "Projects",
  "General",
];

export default function MemoryPage({
  memories,
  loading,
  onAddMemory,
  onUpdateMemory,
  onDeleteMemory,
  onRefresh,
}) {
  const [selectedCategory, setSelectedCategory] = useState("");
  const [newMemoryText, setNewMemoryText] = useState("");
  const [newCategory, setNewCategory] = useState("Preferences");
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState("");

  const [editingId, setEditingId] = useState(null);
  const [editText, setEditText] = useState("");
  const [editCategory, setEditCategory] = useState("General");

  const filteredMemories = selectedCategory
    ? memories.filter((item) => item.category === selectedCategory)
    : memories;

  const handleCreate = async (event) => {
    event.preventDefault();
    const trimmed = newMemoryText.trim();
    if (!trimmed) {
      setError("Please enter a preference or context item to remember.");
      return;
    }

    setSaving(true);
    setError("");
    try {
      await onAddMemory(trimmed, newCategory);
      setNewMemoryText("");
    } catch (err) {
      setError(extractApiError(err, "Could not save memory."));
    } finally {
      setSaving(false);
    }
  };

  const startEdit = (item) => {
    setEditingId(item.id);
    setEditText(item.memory);
    setEditCategory(item.category || "General");
    setError("");
  };

  const cancelEdit = () => {
    setEditingId(null);
    setEditText("");
  };

  const handleSaveEdit = async (memoryId) => {
    const trimmed = editText.trim();
    if (!trimmed) {
      setError("Memory text cannot be empty.");
      return;
    }

    setSaving(true);
    setError("");
    try {
      await onUpdateMemory(memoryId, {
        memory: trimmed,
        category: editCategory,
      });
      setEditingId(null);
      setEditText("");
    } catch (err) {
      setError(extractApiError(err, "Could not update memory."));
    } finally {
      setSaving(false);
    }
  };

  const handleDelete = async (memoryId) => {
    setSaving(true);
    setError("");
    try {
      await onDeleteMemory(memoryId);
      if (editingId === memoryId) {
        setEditingId(null);
      }
    } catch (err) {
      setError(extractApiError(err, "Could not delete memory."));
    } finally {
      setSaving(false);
    }
  };

  return (
    <div className="page-stack">
      <div className="page-header">
        <div>
          <h1 className="page-title">Persistent Memory</h1>
          <p className="page-subtitle">
            Manage saved user preferences and context that help personalize task planning.
          </p>
        </div>

        <button
          type="button"
          className="secondary-button"
          onClick={onRefresh}
          disabled={loading}
        >
          {loading ? "Refreshing..." : "Refresh"}
        </button>
      </div>

      <div className="alert alert-info">
        These entries are stored strictly as your personal preferences and task
        context (never secrets or system rules). Relevant items are automatically
        retrieved when planning new tasks.
      </div>

      {error && (
        <div className="alert alert-error" role="alert">
          {error}
        </div>
      )}

      <section className="panel-card">
        <div className="panel-header">
          <h2>Add Memory</h2>
        </div>

        <form onSubmit={handleCreate} className="task-form">
          <div className="memory-form-row">
            <input
              type="text"
              className="text-input"
              placeholder="e.g., Prefer remote AI internships in Bangalore using Python and FastAPI"
              value={newMemoryText}
              onChange={(e) => setNewMemoryText(e.target.value)}
              disabled={saving}
              maxLength={500}
            />
            <select
              className="select-input"
              value={newCategory}
              onChange={(e) => setNewCategory(e.target.value)}
              disabled={saving}
              aria-label="Memory category"
            >
              {MEMORY_CATEGORIES.map((cat) => (
                <option key={cat} value={cat}>
                  {cat}
                </option>
              ))}
            </select>
            <button
              type="submit"
              className="primary-button"
              disabled={saving || !newMemoryText.trim()}
            >
              {saving ? "Saving..." : "Save Memory"}
            </button>
          </div>
        </form>
      </section>

      <section className="panel-card">
        <div className="panel-header">
          <h2>Saved Preferences & Context ({filteredMemories.length})</h2>

          <div className="example-chips">
            <button
              type="button"
              className={`chip-button ${selectedCategory === "" ? "chip-button-active" : ""}`}
              onClick={() => setSelectedCategory("")}
            >
              All
            </button>
            {MEMORY_CATEGORIES.map((cat) => (
              <button
                key={cat}
                type="button"
                className={`chip-button ${selectedCategory === cat ? "chip-button-active" : ""}`}
                onClick={() => setSelectedCategory(cat)}
              >
                {cat}
              </button>
            ))}
          </div>
        </div>

        {filteredMemories.length === 0 ? (
          <p className="empty-state">
            No saved memories in this view yet. Add a preference above or chat in
            AI Assistant so AgentX can remember useful context.
          </p>
        ) : (
          <div className="memory-list">
            {filteredMemories.map((item) => {
              const isEditing = editingId === item.id;
              return (
                <div key={item.id} className="memory-item">
                  {isEditing ? (
                    <div className="memory-edit-stack">
                      <div className="memory-form-row">
                        <input
                          type="text"
                          className="text-input"
                          value={editText}
                          onChange={(e) => setEditText(e.target.value)}
                          disabled={saving}
                          maxLength={500}
                        />
                        <select
                          className="select-input"
                          value={editCategory}
                          onChange={(e) => setEditCategory(e.target.value)}
                          disabled={saving}
                        >
                          {MEMORY_CATEGORIES.map((cat) => (
                            <option key={cat} value={cat}>
                              {cat}
                            </option>
                          ))}
                        </select>
                      </div>
                      <div className="action-row">
                        <button
                          type="button"
                          className="primary-button"
                          onClick={() => handleSaveEdit(item.id)}
                          disabled={saving}
                        >
                          Save Changes
                        </button>
                        <button
                          type="button"
                          className="secondary-button"
                          onClick={cancelEdit}
                          disabled={saving}
                        >
                          Cancel
                        </button>
                      </div>
                    </div>
                  ) : (
                    <>
                      <div className="memory-item-main">
                        <div className="memory-meta">
                          <span className="status-pill status-pill-completed">
                            {item.category}
                          </span>
                          <span className="meta-line">
                            Saved {new Date(item.created_at).toLocaleString()}
                          </span>
                        </div>
                        <p className="memory-text">{item.memory}</p>
                      </div>
                      <div className="action-row">
                        <button
                          type="button"
                          className="secondary-button"
                          onClick={() => startEdit(item)}
                          disabled={saving}
                        >
                          Edit
                        </button>
                        <button
                          type="button"
                          className="reject-button"
                          onClick={() => handleDelete(item.id)}
                          disabled={saving}
                        >
                          Delete
                        </button>
                      </div>
                    </>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </section>
    </div>
  );
}
