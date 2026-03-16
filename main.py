import argparse
import logging
import tempfile
import zipfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urljoin

import requests
from tqdm import tqdm
from fake_useragent import UserAgent

# Настройка логирования
logging.basicConfig(level=logging.INFO, format='%(levelname)s: %(message)s')
logger = logging.getLogger(__name__)

class BMSTUEpubDownloader:
    """Класс для загрузки и сборки EPUB книги с портала издательства."""
    
    # Пространства имен XML для спецификации EPUB
    NS_OPF = {'opf': 'http://www.idpf.org/2007/opf'}
    NS_CONTAINER = "urn:oasis:names:tc:opendocument:xmlns:container"

    def __init__(self, base_url: str, output_file: str, cookie: str = None, delay: float = 0.1):
        self.base_url = self._normalize_url(base_url)
        self.output_file = Path(output_file).with_suffix('.epub')
        self.delay = delay
        
        # Инициализация сессии для пулинга соединений (ускоряет загрузку)
        self.session = requests.Session()
        ua = UserAgent()
        self.session.headers.update({"User-Agent": ua.random})
        if cookie:
            self.session.headers.update({"Cookie": cookie})

    @staticmethod
    def _normalize_url(url: str) -> str:
        """Гарантирует, что базовый URL заканчивается слешем для корректной работы urljoin."""
        if not url.endswith('/'):
            return url + '/'
        return url

    def _generate_mimetype(self, temp_dir: Path) -> None:
        """Создает файл mimetype строго по спецификации (без переноса строки)."""
        mimetype_path = temp_dir / "mimetype"
        # Записываем как байты, чтобы избежать случайных символов CRLF в Windows
        mimetype_path.write_bytes(b"application/epub+zip")

    def _generate_container_xml(self, temp_dir: Path) -> None:
        """Генерирует META-INF/container.xml через ElementTree."""
        meta_inf_dir = temp_dir / "META-INF"
        meta_inf_dir.mkdir(parents=True, exist_ok=True)
        
        # Создаем структуру XML
        container = ET.Element("container", version="1.0", xmlns=self.NS_CONTAINER)
        rootfiles = ET.SubElement(container, "rootfiles")
        ET.SubElement(rootfiles, "rootfile", {
            "full-path": "OEBPS/content.opf", 
            "media-type": "application/oebps-package+xml"
        })
        
        tree = ET.ElementTree(container)
        container_path = meta_inf_dir / "container.xml"
        # Сохраняем с декларацией XML
        tree.write(container_path, encoding="UTF-8", xml_declaration=True)

    def _fetch_manifest(self, temp_dir: Path) -> list:
        """Скачивает content.opf, сохраняет его и возвращает список файлов для загрузки."""
        oebps_dir = temp_dir / "OEBPS"
        oebps_dir.mkdir(parents=True, exist_ok=True)
        
        opf_url = urljoin(self.base_url, "OEBPS/content.opf")
        logger.info("Получение манифеста (content.opf)...")
        
        response = self.session.get(opf_url)
        response.raise_for_status()
        
        opf_path = oebps_dir / "content.opf"
        opf_path.write_bytes(response.content)
        
        # Парсинг манифеста для поиска всех ассетов
        root = ET.fromstring(response.content)
        items = root.findall('.//opf:item', namespaces=self.NS_OPF)
        
        manifest_files = []
        for item in items:
            href = item.get('href')
            if href:
                manifest_files.append(href)
                
        if not manifest_files:
            raise ValueError("Манифест пуст или не удалось распарсить content.opf")
            
        return manifest_files

    def _download_assets(self, temp_dir: Path, manifest: list) -> None:
        """Загружает все файлы из манифеста с отображением прогресса."""
        oebps_dir = temp_dir / "OEBPS"
        
        with tqdm(total=len(manifest), desc="Загрузка файлов", unit="файл") as pbar:
            for filename in manifest:
                file_url = urljoin(self.base_url, f"OEBPS/{filename}")
                file_path = oebps_dir / filename
                
                # Защита от потенциальных путей с подпапками внутри OEBPS
                file_path.parent.mkdir(parents=True, exist_ok=True)
                
                try:
                    res = self.session.get(file_url, timeout=10)
                    res.raise_for_status()
                    file_path.write_bytes(res.content)
                except requests.exceptions.RequestException as e:
                    logger.error(f"\nОшибка загрузки {filename}: {e}")
                
                time.sleep(self.delay)
                pbar.update(1)

    def _pack_epub(self, temp_dir: Path) -> None:
        """Собирает EPUB архив, соблюдая правила компрессии."""
        logger.info(f"Сборка архива: {self.output_file} ...")
        
        with zipfile.ZipFile(self.output_file, 'w', compression=zipfile.ZIP_DEFLATED) as epub:
            # 1. Mimetype должен быть ПЕРВЫМ файлом в архиве и БЕЗ СЖАТИЯ (ZIP_STORED)
            mimetype_path = temp_dir / "mimetype"
            epub.write(mimetype_path, arcname="mimetype", compress_type=zipfile.ZIP_STORED)
            
            # 2. Добавляем все остальные файлы (с дефляцией)
            for file_path in temp_dir.rglob('*'):
                if file_path.is_file() and file_path.name != "mimetype":
                    # Вычисляем путь внутри архива относительно временной папки
                    arcname = file_path.relative_to(temp_dir)
                    epub.write(file_path, arcname=str(arcname))

    def run(self) -> None:
        """Главный метод, координирующий весь процесс во временной директории."""
        try:
            with tempfile.TemporaryDirectory(prefix="bmstu_epub_") as tmp_dir_name:
                temp_dir = Path(tmp_dir_name)
                logger.info(f"Создана временная директория: {temp_dir}")
                
                self._generate_mimetype(temp_dir)
                self._generate_container_xml(temp_dir)
                
                manifest = self._fetch_manifest(temp_dir)
                logger.info(f"Найдено файлов в манифесте: {len(manifest)}")
                
                self._download_assets(temp_dir, manifest)
                self._pack_epub(temp_dir)
                
            logger.info(f"Успех! Книга сохранена: {self.output_file.absolute()}")
            
        except Exception as e:
            logger.error(f"Критическая ошибка: {e}")
            raise


def parse_args():
    """Настройка аргументов командной строки."""
    parser = argparse.ArgumentParser(
        description="Скачиватель EPUB книг из системы МГТУ им. Баумана (press.bmstu.ru)",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter
    )
    
    parser.add_argument(
        "url", 
        help="Базовый URL книги, получить который можно, зайдя в режим чтения, открыв панель разработчика во вкладке Сеть, отфильтровав запросы по Fetch/XHR и выбрав первый запрос во вкладке Заголовки. Пример: https://press.bmstu.ru/ebooks/2021/03/11/a40a01ba75b65ca66fe5cb555a7cd778/"
    )
    parser.add_argument(
        "-o", "--output", 
        default="book", 
        help="Имя выходного файла (расширение .epub добавится автоматически)"
    )
    parser.add_argument(
        "-c", "--cookie", 
        default=None, 
        help="Строка Cookie из браузера (если сервер выдает 403 Forbidden)"
    )
    parser.add_argument(
        "-d", "--delay", 
        type=float, 
        default=0.05, 
        help="Задержка между HTTP-запросами в секундах (для защиты от бана)"
    )
    
    return parser.parse_args()


if __name__ == "__main__":
    args = parse_args()
    
    downloader = BMSTUEpubDownloader(
        base_url=args.url,
        output_file=args.output,
        cookie=args.cookie,
        delay=args.delay
    )
    
    downloader.run()