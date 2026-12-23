import { createApp } from 'vue'
import App from './App.vue'
import { setupTelegram } from './lib/telegram'
import { router } from './router'
import './styles/base.css'

setupTelegram()
createApp(App).use(router).mount('#app')
