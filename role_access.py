CATEGORIES = ('서버장','총관리자','단속팀장','단속팀','홍보팀장','홍보팀',
              '활동팀장','활동팀','뉴관팀장','뉴관팀')

class ProfileStore:
    def __init__(self, db):
        self.db = db
        with db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS profile_roles (
                    guild_id INTEGER NOT NULL, category TEXT NOT NULL, role_id INTEGER NOT NULL,
                    PRIMARY KEY(guild_id,category), UNIQUE(guild_id,role_id));
                CREATE TABLE IF NOT EXISTS external_permits (
                    guild_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
                    granted INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(guild_id,user_id));
            ''')

    def assign(self, guild_id, category, role_id):
        if category not in CATEGORIES:
            raise ValueError('지원하지 않는 카테고리입니다.')
        with self.db:
                                                                                            
            self.db.execute('DELETE FROM profile_roles WHERE guild_id=? AND (category=? OR role_id=?)',
                            (guild_id,category,role_id))
            self.db.execute('INSERT INTO profile_roles VALUES (?,?,?)',(guild_id,category,role_id))

    def role_categories(self, guild_id):
        return dict(self.db.execute('SELECT role_id,category FROM profile_roles WHERE guild_id=?',(guild_id,)))

    def category(self, guild_id, member_roles):
        mapping = self.role_categories(guild_id)
        for role in sorted(member_roles,reverse=True):
            if role.id in mapping:
                return mapping[role.id]
        return '서버원'

    def has_role_category(self, guild_id, member_roles, categories):
        mapping = self.role_categories(guild_id)
        return any(mapping.get(role.id) in categories for role in member_roles)

    def permit(self, guild_id, user_id):
        row = self.db.execute('SELECT granted FROM external_permits WHERE guild_id=? AND user_id=?',
                              (guild_id,user_id)).fetchone()
        return bool(row and row[0])

    def set_permit(self, guild_id, user_id, granted):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO external_permits VALUES (?,?,?)',
                            (guild_id,user_id,int(granted)))



