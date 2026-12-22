import React from 'react';
import ReactDOM from 'react-dom/client';
import App from './App';
import './application.css';
import { initializeAppearance } from './appearance';

initializeAppearance();

ReactDOM.createRoot(document.getElementById('root')!).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>,
);
