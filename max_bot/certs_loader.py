import os
import tempfile
import certifi
from pathlib import Path

def init_russian_certs():
    """
    Объединяет глобальные сертификаты certifi и сертификаты Минцифры 
    в один временный бандл и прописывает его в переменные окружения.
    """
    current_dir = Path(__file__).resolve().parent
    project_root = current_dir.parent
    
    certs_dir = project_root / "certs"
    root_ca = certs_dir / "russian_trusted_root_ca_pem.crt"
    sub_ca = certs_dir / "russian_trusted_sub_ca_pem.crt"
    
    if root_ca.exists() or sub_ca.exists():
        # Использование системной временной папки (кроссплатформенно: Windows и Linux/Render)
        temp_dir = Path(tempfile.gettempdir())
        temp_dir.mkdir(parents=True, exist_ok=True)
        combined_pem = temp_dir / "combined_ca_certs.pem"
        
        try:
            # Читаем стандартные доверенные сертификаты Python
            with open(certifi.where(), "r", encoding="utf-8") as f:
                standard_certs = f.read()
                
            # Читаем российские сертификаты
            russian_certs = ""
            for cert_file in [root_ca, sub_ca]:
                if cert_file.exists():
                    with open(cert_file, "r", encoding="utf-8") as f:
                        russian_certs += "\n" + f.read()
            
            # Сохраняем все вместе во временный файл
            with open(combined_pem, "w", encoding="utf-8") as f:
                f.write(standard_certs + russian_certs)
            
            # Принудительно заставляем certifi отдавать наш новый путь
            certifi.where = lambda: str(combined_pem)
            
            os.environ["SSL_CERT_FILE"] = str(combined_pem)
            os.environ["REQUESTS_CA_BUNDLE"] = str(combined_pem)
            print("[CERTS] Сертификаты Минцифры РФ успешно интегрированы.")
        except Exception as e:
            print(f"[CERTS-ERROR] Не удалось настроить сертификаты: {e}")
    else:
        print("[CERTS] Файлы сертификатов Минцифры в папке certs/ не найдены. Используются стандартные.")