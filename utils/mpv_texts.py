"""Texts for the optional external video player."""

from utils.translations import get_idioma

_TEXTS = {
    "pt": {
        "menu": "Player de vídeo", "title": "Player de vídeo",
        "intro": "Escolha o player para as prévias de vídeo.",
        "player_label": "Player", "folder_placeholder": "Nenhuma pasta selecionada",
        "default": "FFmpeg (padrão)", "mpv": "MPV (opcional)",
        "folder": "Pasta do libmpv", "choose": "Selecionar pasta", "choose_title": "Selecionar a pasta da biblioteca libmpv",
        "download": "Baixar da internet", "install": "Instalar no sistema",
        "download_hint": "O download salva o libmpv na pasta de dados do usuário, fora do DublaSync.",
        "download_folder_error": "Não foi possível criar ou acessar a pasta para baixar o libmpv:\n{path}\n\nVerifique as permissões de acesso à pasta.",
        "system_hint": "O libmpv é instalado pelo gerenciador de pacotes do sistema. Pode exigir autenticação.",
        "apply": "Aplicar", "cancel": "Cancelar", "source": "Site do mpv", "ready": "Biblioteca encontrada. Clique em Aplicar para usar o MPV.",
        "folder_missing": "A pasta ou biblioteca do libmpv não existe ou foi excluída:\n{path}",
        "library_missing": "Nenhuma biblioteca libmpv foi encontrada. Selecione a pasta que contém a DLL, dylib ou so do libmpv. Uma instalação com apenas mpv.exe não é suficiente.",
        "library_invalid": "Não foi possível carregar o libmpv. Verifique se a biblioteca e suas dependências são compatíveis com a arquitetura do DublaSync e se a versão oferece a API de renderização.",
        "external_folder_required": "Selecione uma pasta externa. O libmpv deve ficar fora do projeto e da pasta do executável do DublaSync.",
        "install_confirm": "Instalar o libmpv e suas dependências usando {manager}?\n\nO gerenciador do sistema verifica os pacotes e pode solicitar autenticação. A instalação altera os pacotes do computador e fica fora do DublaSync. A preferência só será salva ao clicar em Aplicar. Continuar?",
        "no_manager": "Não foi encontrado um gerenciador compatível para instalar o libmpv. Instale a biblioteca pelo gerenciador do seu sistema e selecione sua pasta. Consulte o site do mpv para as opções disponíveis.",
        "download_working": "Consultando o pacote libmpv...", "download_progress": "Baixando libmpv: {percent}%", "extracting": "Verificando e extraindo a biblioteca...", "installing": "Instalando pelo gerenciador do sistema. Aguarde a autenticação, se solicitada.",
        "download_done": "libmpv pronto. Clique em Aplicar para usar o MPV.", "download_error": "Não foi possível obter o libmpv. {error}",
        "download_hash": "O pacote recebido não corresponde ao SHA256 publicado. Nenhum arquivo foi instalado.", "download_metadata": "O fornecedor não publicou um pacote compatível com SHA256 válido.", "download_limit": "O pacote ultrapassou o limite de tamanho permitido.",
        "extractor_missing": "Não foi encontrado um extrator compatível. Instale o 7-Zip ou use o tar do Windows, ou baixe e extraia o pacote mpv-dev manualmente e selecione a pasta.",
        "extract_error": "Não foi possível extrair o pacote com o extrator disponível. Use o 7-Zip atualizado ou extraia o pacote mpv-dev manualmente e selecione a pasta.",
        "archive_invalid": "O pacote contém caminhos ou arquivos inválidos.", "install_error": "O gerenciador não concluiu a instalação. Confira a autenticação e a disponibilidade do pacote no sistema.", "cancelled": "Download cancelado.", "busy": "Aguarde a instalação do sistema terminar antes de fechar esta janela.",
        "runtime_init_error": "Não foi possível iniciar o MPV: {error}", "runtime_render_error": "Não foi possível exibir o quadro pelo MPV: {error}", "runtime_frame_timeout": "O MPV demorou demais para gerar o quadro solicitado.", "runtime_frame_mismatch": "O MPV não confirmou o quadro solicitado.", "runtime_file_error": "Não foi possível abrir o vídeo no MPV: {error}", "runtime_video_track_error": "Não foi possível selecionar a faixa de vídeo no MPV.", "reset": "Player de vídeo",
    },
    "en": {
        "menu": "Video player", "title": "Video player",
        "intro": "Choose the player for video previews.",
        "player_label": "Player", "folder_placeholder": "No folder selected",
        "default": "FFmpeg (default)", "mpv": "MPV (optional)",
        "folder": "libmpv folder", "choose": "Choose folder", "choose_title": "Choose the libmpv library folder",
        "download": "Download from internet", "install": "Install on system",
        "download_hint": "Downloads save libmpv in your user data folder, outside DublaSync.",
        "download_folder_error": "The folder for downloading libmpv could not be created or accessed:\n{path}\n\nCheck the folder access permissions.",
        "system_hint": "libmpv is installed through your system package manager. Authentication may be required.",
        "apply": "Apply", "cancel": "Cancel", "source": "mpv website", "ready": "Library found. Click Apply to use MPV.",
        "folder_missing": "The libmpv folder or library does not exist or has been deleted:\n{path}",
        "library_missing": "No libmpv library was found. Choose the folder containing the libmpv DLL, dylib or so. An installation with only mpv.exe is not sufficient.",
        "library_invalid": "libmpv could not be loaded. Check that the library and its dependencies match the DublaSync architecture and that the version provides the rendering API.",
        "external_folder_required": "Choose an external folder. libmpv must stay outside the project and DublaSync executable folder.",
        "install_confirm": "Install libmpv and its dependencies using {manager}?\n\nThe system package manager verifies packages and may request authentication. Installation changes computer packages and stays outside DublaSync. Your preference is only saved when clicking Apply. Continue?",
        "no_manager": "No compatible package manager was found to install libmpv. Install the library through your system package manager and choose its folder. See the mpv website for available options.",
        "download_working": "Looking up the libmpv package...", "download_progress": "Downloading libmpv: {percent}%", "extracting": "Verifying and extracting the library...", "installing": "Installing through the system package manager. Complete authentication if requested.",
        "download_done": "libmpv is ready. Click Apply to use MPV.", "download_error": "libmpv could not be obtained. {error}",
        "download_hash": "The received package does not match the published SHA256. No files were installed.", "download_metadata": "The provider has not published a compatible package with a valid SHA256.", "download_limit": "The package exceeds the allowed size limit.",
        "extractor_missing": "No compatible extractor was found. Install 7-Zip or use Windows tar, or download and extract the mpv-dev package manually and choose its folder.",
        "extract_error": "The available extractor could not extract this package. Use an up-to-date 7-Zip or extract the mpv-dev package manually and choose its folder.",
        "archive_invalid": "The package contains invalid paths or files.", "install_error": "The package manager did not complete installation. Check authentication and package availability on this system.", "cancelled": "Download cancelled.", "busy": "Wait for system installation to finish before closing this window.",
        "runtime_init_error": "MPV could not start: {error}", "runtime_render_error": "MPV could not display the frame: {error}", "runtime_frame_timeout": "MPV took too long to generate the requested frame.", "runtime_frame_mismatch": "MPV did not confirm the requested frame.", "runtime_file_error": "MPV could not open the video: {error}", "runtime_video_track_error": "MPV could not select the video track.", "reset": "Video player",
    },
    "es": {
        "menu": "Reproductor de vídeo", "title": "Reproductor de vídeo",
        "intro": "Elija el reproductor para las vistas previas de vídeo.",
        "player_label": "Reproductor", "folder_placeholder": "Ninguna carpeta seleccionada",
        "default": "FFmpeg (predeterminado)", "mpv": "MPV (opcional)",
        "folder": "Carpeta de libmpv", "choose": "Seleccionar carpeta", "choose_title": "Seleccionar la carpeta de la biblioteca libmpv",
        "download": "Descargar de internet", "install": "Instalar en el sistema",
        "download_hint": "La descarga guarda libmpv en la carpeta de datos del usuario, fuera de DublaSync.",
        "download_folder_error": "No se pudo crear o acceder a la carpeta para descargar libmpv:\n{path}\n\nCompruebe los permisos de acceso a la carpeta.",
        "system_hint": "libmpv se instala mediante el gestor de paquetes del sistema. Puede exigir autenticación.",
        "apply": "Aplicar", "cancel": "Cancelar", "source": "Sitio de mpv", "ready": "Biblioteca encontrada. Pulse Aplicar para usar MPV.",
        "folder_missing": "La carpeta o biblioteca de libmpv no existe o fue eliminada:\n{path}",
        "library_missing": "No se encontró una biblioteca libmpv. Elija la carpeta que contiene la DLL, dylib o so de libmpv. Una instalación con solo mpv.exe no es suficiente.",
        "library_invalid": "No se pudo cargar libmpv. Compruebe que la biblioteca y sus dependencias coincidan con la arquitectura de DublaSync y que la versión ofrezca la API de renderizado.",
        "external_folder_required": "Seleccione una carpeta externa. libmpv debe quedar fuera del proyecto y de la carpeta del ejecutable de DublaSync.",
        "install_confirm": "¿Instalar libmpv y sus dependencias usando {manager}?\n\nEl gestor del sistema verifica los paquetes y puede solicitar autenticación. La instalación modifica paquetes del equipo y queda fuera de DublaSync. La preferencia solo se guarda al pulsar Aplicar. ¿Continuar?",
        "no_manager": "No se encontró un gestor compatible para instalar libmpv. Instale la biblioteca con el gestor de su sistema y elija su carpeta. Consulte el sitio de mpv para las opciones disponibles.",
        "download_working": "Consultando el paquete libmpv...", "download_progress": "Descargando libmpv: {percent}%", "extracting": "Verificando y extrayendo la biblioteca...", "installing": "Instalando mediante el gestor del sistema. Complete la autenticación si se solicita.",
        "download_done": "libmpv listo. Pulse Aplicar para usar MPV.", "download_error": "No se pudo obtener libmpv. {error}",
        "download_hash": "El paquete recibido no coincide con el SHA256 publicado. No se instaló ningún archivo.", "download_metadata": "El proveedor no publicó un paquete compatible con SHA256 válido.", "download_limit": "El paquete supera el límite de tamaño permitido.",
        "extractor_missing": "No se encontró un extractor compatible. Instale 7-Zip o use tar de Windows, o descargue y extraiga el paquete mpv-dev manualmente y elija su carpeta.",
        "extract_error": "El extractor disponible no pudo extraer el paquete. Use 7-Zip actualizado o extraiga el paquete mpv-dev manualmente y elija su carpeta.",
        "archive_invalid": "El paquete contiene rutas o archivos inválidos.", "install_error": "El gestor no completó la instalación. Revise la autenticación y la disponibilidad del paquete en el sistema.", "cancelled": "Descarga cancelada.", "busy": "Espere a que termine la instalación del sistema antes de cerrar esta ventana.",
        "runtime_init_error": "No se pudo iniciar MPV: {error}", "runtime_render_error": "MPV no pudo mostrar el fotograma: {error}", "runtime_frame_timeout": "MPV tardó demasiado en generar el fotograma solicitado.", "runtime_frame_mismatch": "MPV no confirmó el fotograma solicitado.", "runtime_file_error": "MPV no pudo abrir el vídeo: {error}", "runtime_video_track_error": "MPV no pudo seleccionar la pista de vídeo.", "reset": "Reproductor de vídeo",
    },
}

_TEXTS["pt"].update({
    'validation_working': 'Validando a biblioteca libmpv…',
    'validation_timeout': 'A validação do libmpv excedeu 10 segundos. Verifique a biblioteca e suas dependências.',
    'runtime_restart_required': 'Reinicie o DublaSync antes de usar o MPV novamente ou trocar a versão da biblioteca.',
    'applied_restart': 'Player salvo. Reinicie o DublaSync para usar a nova biblioteca MPV.',
    'runtime_client_timeout': 'O cliente MPV deixou de responder por 10 segundos.',

    "download_done_pending": "libmpv pronto. Clique em Aplicar para usar o MPV. Versões antigas bloqueadas serão removidas ao reiniciar o DublaSync, quando estiverem liberadas.",
    "applied": "Player salvo. Feche e reabra a janela do player para usar a opção escolhida.",
    "fallback": "O MPV não está disponível. O player padrão está em uso. Confira a pasta do libmpv em Configurações > Player de vídeo.",
    "frame_unavailable": "O MPV não gerou o quadro solicitado. A prévia continuará com o player padrão.",
})
_TEXTS["en"].update({
    'validation_working': 'Validating libmpv…',
    'validation_timeout': 'libmpv validation exceeded 10 seconds. Check the library and its dependencies.',
    'runtime_restart_required': 'Restart DublaSync before using MPV again or changing library versions.',
    'applied_restart': 'Player saved. Restart DublaSync to use the new MPV library.',
    'runtime_client_timeout': 'The MPV client did not respond for 10 seconds.',

    "download_done_pending": "libmpv is ready. Click Apply to use MPV. Locked older versions will be removed when DublaSync restarts, once released.",
    "applied": "Player saved. Close and reopen the player window to use the selected option.",
    "fallback": "MPV is unavailable. The default player is in use. Check the libmpv folder in Settings > Video player.",
    "frame_unavailable": "MPV did not generate the requested frame. The preview will continue with the default player.",
})
_TEXTS["es"].update({
    'validation_working': 'Validando libmpv…',
    'validation_timeout': 'La validación de libmpv superó los 10 segundos. Revise la biblioteca y sus dependencias.',
    'runtime_restart_required': 'Reinicie DublaSync antes de volver a usar MPV o cambiar la versión de la biblioteca.',
    'applied_restart': 'Reproductor guardado. Reinicie DublaSync para usar la nueva biblioteca MPV.',
    'runtime_client_timeout': 'El cliente MPV no respondió durante 10 segundos.',

    "download_done_pending": "libmpv listo. Pulse Aplicar para usar MPV. Las versiones antiguas bloqueadas se eliminarán al reiniciar DublaSync, cuando estén liberadas.",
    "applied": "Reproductor guardado. Cierre y vuelva a abrir la ventana del reproductor para usar la opción elegida.",
    "fallback": "MPV no está disponible. Se está usando el reproductor predeterminado. Revise la carpeta de libmpv en Configuración > Reproductor de vídeo.",
    "frame_unavailable": "MPV no generó el fotograma solicitado. La vista previa continuará con el reproductor predeterminado.",
})


def mtr(key: str, **values) -> str:
    text = _TEXTS.get(get_idioma(), _TEXTS["pt"]).get(key, _TEXTS["pt"].get(key, key))
    return text.format(**values) if values else text


mpv_text = mtr
