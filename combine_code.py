import os

# Имя итогового файла
OUTPUT_FILE = "all_code_combined.txt"

# Папки, которые будут игнорироваться (чтобы не перегружать файл)
IGNORE_DIRS = {
    '.git', 'node_modules', '__pycache__', '.venv', 'venv', 
    'env', '.idea', '.vscode', 'build', 'dist'
}

# Исключаемые файлы (сам скрипт и итоговый файл исключаются автоматически)
IGNORE_FILES = {OUTPUT_FILE, os.path.basename(__file__)}

# Исключаемые расширения (бинарные файлы, изображения и т.д.)
IGNORE_EXTENSIONS = {
    '.png', '.jpg', '.jpeg', '.gif', '.ico', '.pdf', '.zip', 
    '.tar', '.gz', '.mp3', '.mp4', '.exe', '.dll', '.so', '.pyc',
    '.woff', '.woff2', '.ttf', '.eot'
}

def generate_tree(startpath):
    """Генерирует текстовую структуру каталогов."""
    tree = []
    for root, dirs, files in os.walk(startpath):
        # Модифицируем dirs на месте, чтобы os.walk не заходил в игнорируемые папки
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        
        level = root.replace(startpath, '').count(os.sep)
        indent = ' ' * 4 * level
        folder_name = os.path.basename(root)
        
        if folder_name:
            tree.append(f"{indent}📁 {folder_name}/")
            
        sub_indent = ' ' * 4 * (level + 1)
        for f in files:
            ext = os.path.splitext(f)[1].lower()
            if f not in IGNORE_FILES and ext not in IGNORE_EXTENSIONS:
                tree.append(f"{sub_indent}📄 {f}")
    return '\n'.join(tree)

def write_contents(startpath, out_file):
    """Записывает содержимое файлов."""
    for root, dirs, files in os.walk(startpath):
        dirs[:] = [d for d in dirs if d not in IGNORE_DIRS]
        
        for file in files:
            ext = os.path.splitext(file)[1].lower()
            if file in IGNORE_FILES or ext in IGNORE_EXTENSIONS:
                continue
                
            full_path = os.path.join(root, file)
            relative_path = os.path.relpath(full_path, startpath)
            
            # Разделитель между файлами
            out_file.write("\n" + "="*80 + "\n")
            out_file.write(f"FILE: {relative_path}\n")
            out_file.write("="*80 + "\n\n")
            
            try:
                with open(full_path, 'r', encoding='utf-8', errors='replace') as f:
                    out_file.write(f.read())
            except Exception as e:
                out_file.write(f"[Не удалось прочитать файл: {e}]\n")
            out_file.write("\n")

def main():
    # Определение папки, в которой находится сам скрипт
    current_dir = os.path.dirname(os.path.abspath(__file__))
    output_path = os.path.join(current_dir, OUTPUT_FILE)
    
    print("Анализ структуры директории...")
    tree_str = generate_tree(current_dir)
    
    print("Сборка содержимого файлов...")
    with open(output_path, 'w', encoding='utf-8') as out_file:
        out_file.write("========================================================================\n")
        out_file.write("СТРУКТУРА ПРОЕКТА\n")
        out_file.write("========================================================================\n\n")
        out_file.write(tree_str)
        out_file.write("\n\n")
        
        write_contents(current_dir, out_file)
        
    print(f"Готово! Результат сохранен в файл: {OUTPUT_FILE}")

if __name__ == "__main__":
    main()