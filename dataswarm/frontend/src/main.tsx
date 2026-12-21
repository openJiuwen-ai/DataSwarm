import './i18n';
import './styles/foundation.css';
import './styles/themes/default/light.css';
import './index.css';
import React from 'react';
import ReactDOM from 'react-dom/client';
import { EmbedApp } from './EmbedApp';

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <EmbedApp />
  </React.StrictMode>,
);
