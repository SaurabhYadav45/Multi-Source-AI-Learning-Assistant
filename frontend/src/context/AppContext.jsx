import { createContext, useContext, useState, useEffect } from 'react';

const AppContext = createContext();

// A browser secure-context fallback UUID generator.
// Web Cryptography API is disabled by browsers in insecure contexts (like HTTP IP addresses).
const generateUUID = () => {
  if (typeof window !== 'undefined' && window.crypto && window.crypto.randomUUID) {
    return window.crypto.randomUUID();
  }
  return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, function (c) {
    const r = (Math.random() * 16) | 0;
    const v = c === 'x' ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
};

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL || 'http://localhost:8000';
const DEFAULT_MODEL = 'deepseek';
const FALLBACK_MODELS = [
  { id: 'deepseek', label: 'DeepSeek', display_name: 'DeepSeek V4 Pro', provider: 'DeepSeek', model_name: 'deepseek-v4-pro', is_default: true, configured: true },
  { id: 'gemini', label: 'Gemini', display_name: 'Gemini 4 Hydrogen', provider: 'Google', model_name: 'gemini-4-hydrogen', is_default: false, configured: true },
];

/**
 * Global application state provider for workspace sessions, ingested sources,
 * selected LLM provider (defaulting to DeepSeek), and SSE chat streaming.
 * All workspace history and user preferences persist automatically to localStorage.
 */
export const AppProvider = ({ children }) => {
  // Load initial sessions from localStorage or create a default session
  const [sessions, setSessions] = useState(() => {
    const saved = localStorage.getItem('learning_assistant_sessions');
    if (saved) {
      try {
        const parsed = JSON.parse(saved);
        if (Array.isArray(parsed) && parsed.length > 0) {
          return parsed;
        }
      } catch (e) {
        console.error('Failed to parse sessions', e);
      }
    }
    const defaultId = generateUUID();
    return [{
      id: defaultId,
      name: 'Default Workspace',
      sources: [],
      messages: []
    }];
  });

  // Load activeSessionId from localStorage or default to the first session
  const [activeSessionId, setActiveSessionId] = useState(() => {
    const saved = localStorage.getItem('learning_assistant_active_id');
    if (saved && saved !== 'undefined' && sessions.some(s => s.id === saved)) {
      return saved;
    }
    return sessions[0]?.id || '';
  });

  // Selected LLM model (DeepSeek is default)
  const [selectedModel, setSelectedModel] = useState(() => {
    const saved = localStorage.getItem('learning_assistant_model');
    if (saved && ['deepseek', 'gemini'].includes(saved)) {
      return saved;
    }
    return DEFAULT_MODEL;
  });

  const [availableModels, setAvailableModels] = useState(FALLBACK_MODELS);

  // Track global loading states (e.g. document uploading)
  const [isUploading, setIsUploading] = useState(false);

  // Sync sessions state to localStorage on changes
  useEffect(() => {
    localStorage.setItem('learning_assistant_sessions', JSON.stringify(sessions));
  }, [sessions]);

  // Sync activeSessionId to localStorage on changes
  useEffect(() => {
    if (activeSessionId) {
      localStorage.setItem('learning_assistant_active_id', activeSessionId);
    }
  }, [activeSessionId]);

  // Sync selectedModel to localStorage on changes
  useEffect(() => {
    localStorage.setItem('learning_assistant_model', selectedModel);
  }, [selectedModel]);

  // Fetch supported models & configuration status from backend on startup
  // so the header selector can show green/amber API key readiness indicators.
  useEffect(() => {
    let cancelled = false;
    fetch(`${API_BASE_URL}/api/models`)
      .then(res => (res.ok ? res.json() : null))
      .then(data => {
        if (!cancelled && data && Array.isArray(data.models) && data.models.length > 0) {
          setAvailableModels(data.models);
        }
      })
      .catch(() => {
        // Keep fallback model list if backend is offline during initial render
      });
    return () => {
      cancelled = true;
    };
  }, []);

  // Get current active session object
  const activeSession = sessions.find(s => s.id === activeSessionId) || sessions[0];

  // Helper to add a new session
  const createNewSession = (name = 'New Workspace') => {
    const newId = generateUUID();
    const newSession = {
      id: newId,
      name,
      sources: [],
      messages: []
    };
    setSessions(prev => [...prev, newSession]);
    setActiveSessionId(newId);
    return newId;
  };

  // Helper to rename an existing session
  const renameSession = (id, newName) => {
    setSessions(prev => prev.map(s => (s.id === id ? { ...s, name: newName } : s)));
  };

  // Helper to delete an entire session (calls API to clean up vectors first)
  const removeSession = async (id) => {
    try {
      fetch(`${API_BASE_URL}/api/sessions/${encodeURIComponent(id)}`, { method: 'DELETE' }).catch(err =>
        console.error('Failed to delete backend session storage', err)
      );

      // Compute remaining workspaces synchronously from current state so deleting the
      // active or last workspace immediately points activeSessionId to a valid ID.
      const remaining = sessions.filter(s => s.id !== id);
      if (remaining.length === 0) {
        const defaultId = generateUUID();
        const fallbackSession = {
          id: defaultId,
          name: 'Default Workspace',
          sources: [],
          messages: []
        };
        setSessions([fallbackSession]);
        setActiveSessionId(defaultId);
      } else {
        setSessions(remaining);
        if (activeSessionId === id) {
          setActiveSessionId(remaining[0].id);
        }
      }
    } catch (e) {
      console.error('Delete session error', e);
    }
  };

  // Upload or ingest a source file/link
  const uploadSource = async (sourceType, payload) => {
    const targetSessionId = activeSession?.id || activeSessionId;
    if (!targetSessionId) {
      throw new Error('No active workspace selected.');
    }

    setIsUploading(true);
    try {
      const formData = new FormData();
      formData.append('source_type', sourceType);
      formData.append('session_id', targetSessionId);
      formData.append('model', selectedModel);

      let sourceName = '';
      if (sourceType === 'pdf' || sourceType === 'pptx') {
        formData.append('file', payload);
        sourceName = payload.name;
      } else {
        formData.append('url', payload);
        sourceName = payload;
      }

      const res = await fetch(`${API_BASE_URL}/api/process`, {
        method: 'POST',
        body: formData,
      });

      if (!res.ok) {
        if (res.status === 429) {
          throw new Error('Rate limit exceeded (5 uploads per minute). Please wait a moment before uploading another source.');
        }
        const errDetail = await res.json().catch(() => ({ detail: 'Upload failed' }));
        throw new Error(errDetail.detail || 'Internal server error during upload');
      }

      const data = await res.json();

      // Append source metadata to frontend state upon backend ingestion success
      setSessions(prev => prev.map(s => {
        if (s.id === targetSessionId) {
          if (s.sources.some(src => src.name === sourceName)) return s;
          return {
            ...s,
            sources: [
              ...s.sources,
              {
                name: sourceName,
                type: sourceType,
                date: new Date().toLocaleDateString(),
                summary: data.summary || 'Context successfully processed.'
              }
            ]
          };
        }
        return s;
      }));

      return data;
    } finally {
      setIsUploading(false);
    }
  };

  // Remove a specific source file/link from a session
  const deleteSource = async (sourceName) => {
    const targetSessionId = activeSession?.id || activeSessionId;
    try {
      const res = await fetch(
        `${API_BASE_URL}/api/sessions/${encodeURIComponent(targetSessionId)}/sources?source=${encodeURIComponent(sourceName)}`,
        { method: 'DELETE' }
      );

      if (!res.ok) {
        const errDetail = await res.json().catch(() => ({ detail: 'Failed to delete source from backend storage' }));
        throw new Error(errDetail.detail || 'Failed to delete source from backend storage');
      }

      setSessions(prev => prev.map(s => {
        if (s.id === targetSessionId) {
          return {
            ...s,
            sources: s.sources.filter(src => src.name !== sourceName)
          };
        }
        return s;
      }));
    } catch (err) {
      console.error('Delete source failed', err);
      throw err;
    }
  };

  // Stream conversational RAG response from backend
  const sendChatMessage = async (userMessageText) => {
    if (!userMessageText.trim() || !activeSession) return;

    // Capture targetSessionId and targetModel before async work so switching tabs or models
    // mid-stream never writes citations or tokens into the wrong workspace/message.
    const targetSessionId = activeSession.id;
    const targetModel = selectedModel;
    const userMsg = { role: 'user', content: userMessageText };
    const assistantPlaceholderId = generateUUID();
    const assistantMsg = {
      id: assistantPlaceholderId,
      role: 'assistant',
      content: '',
      citations: [],
      model: targetModel,
      isStreaming: true
    };

    const currentHistory = [...activeSession.messages];

    setSessions(prev => prev.map(s => {
      if (s.id === targetSessionId) {
        const isFirstMessage = s.messages.length === 0;
        const currentName = s.name;
        let newName = currentName;

        if (isFirstMessage && (currentName === 'New Workspace' || currentName === 'Default Workspace')) {
          const words = userMessageText.trim().split(/\s+/);
          const firstWords = words.slice(0, 5).join(' ');
          newName = firstWords.length > 30 ? firstWords.substring(0, 30) + '...' : firstWords;
          newName = newName.charAt(0).toUpperCase() + newName.slice(1);
        }

        return {
          ...s,
          name: newName,
          messages: [...s.messages, userMsg, assistantMsg]
        };
      }
      return s;
    }));

    try {
      const response = await fetch(`${API_BASE_URL}/api/chat/stream`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          session_id: targetSessionId,
          message: userMessageText,
          history: currentHistory.map(m => ({ role: m.role, content: m.content })),
          model: targetModel,
        })
      });

      if (!response.ok) {
        if (response.status === 429) {
          throw new Error('Rate limit exceeded (5 requests per minute). Please wait a moment before sending another message.');
        }
        const errDetail = await response.json().catch(() => null);
        throw new Error(errDetail?.detail || 'Chat network query failed');
      }

      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';

      while (true) {
        const { value, done } = await reader.read();
        if (done) break;

        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';

        for (const line of lines) {
          const cleanLine = line.trim();
          if (!cleanLine.startsWith('data: ')) continue;

          // Parse each SSE JSON packet independently so malformed frames are skipped,
          // while structured backend { type: 'error' } packets still abort the stream cleanly.
          let data;
          try {
            data = JSON.parse(cleanLine.substring(6));
          } catch (e) {
            console.error('Error parsing SSE line', e);
            continue;
          }

          if (data.type === 'citations') {
            setSessions(prev => prev.map(s => {
              if (s.id === targetSessionId) {
                return {
                  ...s,
                  messages: s.messages.map(m =>
                    m.id === assistantPlaceholderId
                      ? { ...m, citations: data.citations || [], model: data.model || targetModel }
                      : m
                  )
                };
              }
              return s;
            }));
          } else if (data.type === 'token') {
            setSessions(prev => prev.map(s => {
              if (s.id === targetSessionId) {
                return {
                  ...s,
                  messages: s.messages.map(m =>
                    m.id === assistantPlaceholderId
                      ? { ...m, content: m.content + (data.content || '') }
                      : m
                  )
                };
              }
              return s;
            }));
          } else if (data.type === 'error') {
            throw new Error(data.detail || 'Stream generation failed');
          }
        }
      }

      setSessions(prev => prev.map(s => {
        if (s.id === targetSessionId) {
          return {
            ...s,
            messages: s.messages.map(m =>
              m.id === assistantPlaceholderId
                ? { ...m, isStreaming: false }
                : m
            )
          };
        }
        return s;
      }));
    } catch (error) {
      console.error('Streaming connection error', error);
      setSessions(prev => prev.map(s => {
        if (s.id === targetSessionId) {
          return {
            ...s,
            messages: s.messages.map(m =>
              m.id === assistantPlaceholderId
                ? { ...m, content: `Error: ${error.message || 'Connection lost'}`, isStreaming: false }
                : m
            )
          };
        }
        return s;
      }));
    }
  };

  // Fetch an auto-generated 5-question quiz for the session
  const fetchQuiz = async (sessionId, modelOverride = null) => {
    const modelToUse = modelOverride || selectedModel;
    const res = await fetch(
      `${API_BASE_URL}/api/sessions/${encodeURIComponent(sessionId)}/quiz?model=${encodeURIComponent(modelToUse)}`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ model: modelToUse }),
      }
    );
    if (!res.ok) {
      if (res.status === 429) {
        throw new Error('Rate limit exceeded (5 requests per minute). Please wait a moment before generating a quiz.');
      }
      const errDetail = await res.json().catch(() => ({ detail: 'Failed to generate quiz' }));
      throw new Error(errDetail.detail || 'Internal server error during quiz generation');
    }
    return await res.json();
  };

  return (
    <AppContext.Provider value={{
      sessions,
      activeSessionId,
      activeSession,
      isUploading,
      selectedModel,
      availableModels,
      setSelectedModel,
      setActiveSessionId,
      createNewSession,
      renameSession,
      removeSession,
      uploadSource,
      deleteSource,
      sendChatMessage,
      fetchQuiz
    }}>
      {children}
    </AppContext.Provider>
  );
};

// eslint-disable-next-line react-refresh/only-export-components
export const useApp = () => {
  const context = useContext(AppContext);
  if (!context) {
    throw new Error('useApp must be used inside an AppProvider wrapper');
  }
  return context;
};
